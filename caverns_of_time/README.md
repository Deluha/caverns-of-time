# caverns_of_time

## Purpose & scope

The importable package. It is generic: nothing here names a consumer or assumes a consumer's schema
(hard rule 1). It holds the version, the shared exceptions, the console helpers and, so far, six
components: Nozdormu, the migration ledger, Chromie, the command line, Infinite, the schema fingerprint,
Epochs, the snapshots of opted-in tables (their registry, the snapshot, the catalog, a table as of an epoch, the
difference of two epochs and their deletion), Murozond, the classifier of destructive SQL, which guards `apply`, and
Timewalking, the rebuild of the schema at a past ledger version in a scratch database.

## Files & entry points

| File | Holds |
|---|---|
| `__init__.py` | `__version__`, read from the installed distribution's metadata |
| `errors.py` | The exception types, all in one module |
| `_connection.py` | Shared private plumbing, not a component: the `Connection` and `Cursor` protocols, the connection guard and the writable check (`check_connection`, `check_writable`), the transaction helpers, the advisory lock every Caverns write takes, polled for and never waited for in the server (`ADVISORY_LOCK_KEY`, `lock`; `session_lock` for what spans transactions, a whole `apply` or `install` run or a snapshot's REPEATABLE READ `transaction`, whose failed release is a `CavernsError`), `autocommit` (a cursor with autocommit on and a session `lock_timeout`, both restored, for a step that runs outside a transaction) and its lock timeout (`DEFAULT_LOCK_TIMEOUT`, `set_lock_timeout`), the SQLSTATE reader `sqlstate`, the error text a record keeps (`recorded_error`), `exists` (a boolean query's answer), a `read_only` transaction that can be REPEATABLE READ, the ledger's vocabulary the components share (`OWN_CHANGESET_NAME`, the `OUTCOME_*` strings and the `*_EXISTS_SQL` checks of the ledger and the epoch tables), the name, limit and lock timeout validation (`validate_name`, `validate_limit`, `validate_lock_timeout`), the pinned search path and settings (`pin_search_path`, `pin_output_settings`, `pin_definition_settings`), the one-statement check runner and the collection-of-names guard |
| `_dump.py` | Shared private baseline-dump handling, not a component: `read` (a plain-format dump file as UTF-8 text), `load` (the checked `Path` argument, the file read and scanned), `restorable` (without the `\restrict` lines outside quotes and comments), `problems` (what a restore may not run), `checksum` and `record`, the one writer of `caverns.schema_dump`; only `record` touches a database |
| `_fingerprint.py` | Shared private fingerprint machinery, not a component: `Fingerprint`, the catalog queries, the document and its hash, the default, watched and missing schemas, `Difference`, `restrict` and `compare`, `differences_from` (a database against a recorded fingerprint, shared by `drift` and Timewalking), and the storage of fingerprints in `caverns.fingerprint` (`record`, `latest`, `fingerprint_at`, `fingerprinted_versions`) |
| `_sql.py` | Shared private SQL reading, not a component: the lexer and the splitter of SQL text into statements of tokens (`split`, `Statement`, `Token`, `Kind`), `without_bom`, the one place a leading byte-order mark is dropped, `remove_outside_quotes` (a pattern's matches outside quotes and comments) and `rollback_verb` (whether a statement rolls its transaction back); no database access |
| `console.py` | The console helpers: status lines with their icons, tables and JSON, `text` (undecorated output, used by `chromie show`), the confirmation prompt (`confirm`, `interactive`), `guarded_output` (the encoding switch and the closing flush around a command); the only module that prints or reads |
| `chromie.py` | Chromie: the `chromie` command's parsing, connection configuration and dispatch (command flow only) |
| `nozdormu.py` | Nozdormu: the `Step` and `Changeset` model, the checksum, the loaders, the ledger, `install`, `preflight`, `history`, `apply` (with Murozond's guard, the acknowledgement record and the drift refusal and record) and `baseline`; it re-exports `Connection`, whose contract lives in `_connection.py`, and offers the package-internal accessors `own_changeset()` and `require_installed()` (not public) |
| `infinite.py` | Infinite: `fingerprint` and the `Fingerprint` it returns, `drift` and the `Drift` and `Difference` it returns |
| `murozond.py` | Murozond: `classify` and the `Classification`, `Finding` and `Risk` it returns; pure, no database and no Nozdormu import |
| `epochs.py` | Epochs: the registry of tracked tables (`register`, `unregister`, `tracked`, `TrackedTable`) in `caverns.epoch_table`, `snapshot`, `catalog`, `as_of`, `diff`, `delete` and the `Epoch`, `EpochTable`, `Column`, `TableAt` and `EpochDiff` (with `TableDiff`, `ColumnChange`, `RowChange`) they return |
| `timewalking.py` | Timewalking: `timewalk` (the schema at a ledger version rebuilt in a scratch database) and the `Timewalk`, `Replayed` and `Skipped` it returns, `show` (the archived SQL of a ledger row, an `ArchivedStep`) and `record_dump` (a dump attached to a baseline row) |

## How it works

Each component is one module behind its own facade; Nozdormu is the first.
The flow is install, then preflight, then apply; baseline adopts a database that already has the effects.

**Nozdormu, the model.** A `Step` is a label, SQL and an optional check; a `Changeset` is a name and an
ordered list of steps. Both are frozen and validated when built. A changeset comes from a Python list or
from a directory (`Changeset.from_directory`): every `*.sql` file of that directory, not its
sub-directories, is a step in file-name order, labelled with the file name minus `.sql`;
`<label>.check.sql` is the check of the step `<label>.sql`. Other files are ignored. A step is also
readable from one file (`Step.from_file`).

A step whose SQL starts with the line `-- caverns:no-transaction` runs outside a transaction (for `CREATE INDEX
CONCURRENTLY`, `REINDEX CONCURRENTLY`, `VACUUM`, `ALTER TYPE ... ADD VALUE` on a server that refuses it in a
transaction). The marker is the first line after any leading ASCII whitespace, exactly that text (case-sensitive;
trailing whitespace on the line is ignored), for a Python list and a file alike; `Step.transactional` is `False`
for it. Such a step must hold exactly one statement (`ChangesetError` otherwise, counted by Caverns' SQL lexer;
comments are not statements). The marker is part of the SQL, so the checksum covers it and the ledger is unchanged.
Some SQL builds a step but is refused when `apply` is to run it (see apply).

One leading byte-order mark (U+FEFF, which some editors write) is ignored wherever a step's SQL or check is read or
run: the marker, the statement count, the guard, `apply` and a timewalk. The step's text, the step archive and the
checksum keep it, so a row recorded with it still matches its file. A second one, or one elsewhere in the text, is
part of what PostgreSQL reads. Two kinds of file baselined under v0.1.0 are now a `ChangesetError` when the changeset
is built, so every command that loads it stops: one whose mark hid the marker line and that holds several statements,
and one holding only the mark. The way out: delete the marker line (removing the mark alone is not enough), or give the
empty file a comment such as `-- nothing to run`; the step is then a `conflict`, and `apply(accept=[label])`
(`chromie apply --accept LABEL`) records the new text and runs nothing for it.

**Nozdormu, the ledger.** Every recorded change is a row of `caverns.ledger`. Caverns creates it itself:
`install(connection)` applies Caverns' own changeset (named `caverns`, nine steps: `ledger`, then `fingerprint`,
the table of recorded fingerprints, then `epochs`, the epoch tables, then `privileges`, below, then `fingerprint_server`,
the fingerprint table's `server_version` column, then `acknowledgement`, the table of acknowledged risky steps, then `drift`, the table of drift a run proceeded past, then `archive`, the table of step SQL, then `schema_dump`, the table of baseline dumps) and records each step as a ledger row, in the same transaction as its DDL.
Installing again writes nothing and returns `[]`. Until the ledger exists, reading it behaves as an empty
ledger; that is how the own changeset bootstraps. A database installed before the `fingerprint`, the `epochs`, the
`privileges`, the `fingerprint_server`, the `acknowledgement`, the `drift`, the `archive` or the `schema_dump` step existed lacks its row: call `install()` again after upgrading, which applies each missing step
as a pending step; until then `preflight`, `apply` and `baseline` raise `LedgerNotInstalled` (`history` needs only
the ledger table and keeps working), and so do the epoch functions until `epochs` is applied. `drift` raises it before
the `fingerprint` step; before the `epochs` step it does so only given a changeset (its `preflight` runs first):
without one it checks only `caverns.fingerprint` and its `server_version` column (`LedgerNotInstalled`: "the fingerprint table is out of date", until `install()` adds it). `install` records no fingerprint.

**Nozdormu, privileges.** The own step `privileges` revokes every privilege of `PUBLIC` on the schema `caverns`,
on its tables, its sequences and its functions (`REVOKE ALL ... FROM PUBLIC`); its check is that `PUBLIC` holds none
of them. A function is executable by `PUBLIC` unless revoked, so a later own step that adds a function revokes it
itself (a test asserts that `PUBLIC` can execute no function of `caverns` after `install`); Caverns sets no default
privileges. Only the schema's owner and the roles it grants to can use the ledger afterwards. Before applying
anything `install` also refuses, with a `CavernsError` and nothing written, a `caverns` schema, or a relation in it,
owned by a role whose privileges the current role does not inherit (`schema caverns is owned by role
alice, whose privileges role bob does not inherit: run install as alice or a member that inherits its privileges`; a member granted `WITH INHERIT
FALSE` is refused too, as it cannot `REVOKE` or `ALTER`); a schema owned by a role the current role is a member of
that inherits its privileges is accepted. The grants a role needs to run `apply`, `baseline`, `register`, `unregister`, `snapshot` and
`delete` (it need not own anything, and an identity sequence needs no grant of its own):

```sql
GRANT USAGE ON SCHEMA caverns TO runner;
GRANT SELECT, INSERT ON caverns.ledger, caverns.fingerprint, caverns.epoch, caverns.epoch_source,
    caverns.epoch_row, caverns.epoch_deletion, caverns.acknowledgement, caverns.drift, caverns.step_archive, caverns.schema_dump TO runner;
GRANT SELECT, INSERT, UPDATE, DELETE ON caverns.epoch_table TO runner;  -- the mutable registry
GRANT DELETE ON caverns.epoch_row TO runner;                           -- `delete` removes a deleted epoch's rows
```

A run with `on_drift="warn"` that fails records its `failed` row together with the drift, so a runner without the
`caverns.drift` grant cannot record that failure (a `CavernsError`, as for any unrecordable failure).
Reading (`preflight`, `history`, `drift`, `catalog`, `as_of`, `diff`) needs `USAGE` and `SELECT` only. `install`
runs as the schema's owner or a member of the owner's role that inherits its privileges. The append-only triggers guard against mistakes, not
against the schema's owner or a superuser, who can drop or disable them (`install` then refuses the ledger, below).
**Upgrade:** run `install()` once after upgrading, as the owner; it applies `privileges`, after which a role that used
the schema only through `PUBLIC` needs the grants above.

**The ledger's triggers.** The ledger is append-only because of two triggers, `ledger_no_update_delete` and
`ledger_no_truncate`. When `caverns.ledger` exists and one is missing, disabled or enabled for replicas only,
`install` refuses with a `CavernsError`, nothing written (only `install` checks this; `ENABLE ALWAYS` is accepted). The
check reads only each trigger's name and whether it is enabled: a same-named trigger or function changed to do nothing
is not noticed. Rows of such a ledger may have been changed, so check them first; Caverns repairs nothing by itself.
Then, as the schema's owner, run these statements, which create the function and the triggers again, each trigger
enabled:

```sql
CREATE OR REPLACE FUNCTION caverns.ledger_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'caverns.ledger is append-only: % refused', TG_OP;
END
$$;
REVOKE ALL ON FUNCTION caverns.ledger_append_only() FROM PUBLIC;
CREATE OR REPLACE TRIGGER ledger_no_update_delete BEFORE UPDATE OR DELETE ON caverns.ledger
    FOR EACH ROW EXECUTE FUNCTION caverns.ledger_append_only();
CREATE OR REPLACE TRIGGER ledger_no_truncate BEFORE TRUNCATE ON caverns.ledger
    FOR EACH STATEMENT EXECUTE FUNCTION caverns.ledger_append_only();
```

After `DISABLE TRIGGER ALL` the table's internal foreign-key triggers stay disabled too: a superuser restores them
with `ALTER TABLE caverns.ledger ENABLE TRIGGER ALL`.

**Nozdormu, preflight.** `preflight(connection, changeset)` reports one `StepStatus` (step, status and the
ledger row that decided it, if any) per step in changeset order and writes nothing: it runs in one
read-only transaction that is always rolled back. It decides the ledger first, then the check:

| Status | When |
|---|---|
| `applied` | the latest non-failed row (a `baseline` row included) has the step's checksum |
| `conflict` | the latest row of the step that is not `failed` has another checksum (the SQL was edited) |
| `pending` | no such row, and the step has no check or its check is false |
| `unknown` | no such row, but the check is true: the effect is present and nothing recorded it |
| `before_baseline` | no such row, and the step sits at or before the baseline's step: it was added after the baseline was taken, so nothing says whether the database has its effect; its check is not run |

`preflight` takes no lock and never waits for another runner: the ledger and the checks are read in one REPEATABLE
READ snapshot, so a step committed meanwhile is not read as `unknown` by a check that selects from a table or catalog.
`to_regclass()` and functions like it see the newest catalog whatever the snapshot, so such a check can still report
that step `unknown`. A step outside a transaction that is in progress has its effect before its row, so it can read as
`unknown` too. Run `preflight` again after that run ends; `apply` reads under Caverns' lock and sees neither.

A `failed` row never decides a status. A step's check runs only when the ledger is silent about the step.
A check is exactly one statement, counted by Caverns' SQL lexer before it runs (`ChangesetError` otherwise, and
that check is not executed; earlier steps' checks may have run); a trailing `;` and comments are not statements.

*A check on what an earlier pending step creates.* The checks of all steps the ledger is silent about run before any
step runs, so on a new database a check that names a table or column not yet there cannot be run. It has no status:
`preflight` and `apply` raise `ChangesetError` (`the check of step '002_email' failed: relation "app.users" does not
exist`; `chromie status` and `apply` exit 2) and no step runs. `CASE`, `AND` and a `'app.users'::regclass` cast do not
help: PostgreSQL resolves the name before it evaluates anything. Ask the catalogs through `to_regclass()`, which is
null for a missing table or schema. This check is false on a new database (`pending`) and before the column is added
(`pending`), and true once it is there (`applied` with its ledger row, else `unknown`):

```sql
SELECT EXISTS (SELECT 1 FROM pg_attribute
    WHERE attrelid = to_regclass('app.users') AND attname = 'email' AND NOT attisdropped)
```

A check on the rows of such a table cannot be written this way: give the step no check (it is then `pending` until
the ledger records it) and write its SQL so that running it on data already there is harmless.

A step inserted before the baseline's step is `before_baseline`, not applied: `apply` refuses the run until the
step is acknowledged (below); add new steps after the baseline's step to avoid it. A
`baseline` row whose step the changeset no longer has makes preflight and apply refuse (`ChangesetError`);
because the ledger is append-only, the way out is a new changeset name. Keep the baseline's step in the changeset.

**Nozdormu, apply.** `apply(connection, changeset, *, reapply=(), accept=(), acknowledge=(), lock_timeout=5.0)` runs preflight, then walks the
steps in changeset order: `applied` is skipped, `pending` runs. The whole run holds Caverns' advisory lock at session
level (preflight, the writable check, the drift check and every step), so it needs a direct connection or a
session-mode pooler. A second runner waits (below), then reads the ledger as the first left it: the first's steps are
`applied`, its changes are in the latest fingerprint, and the second's arguments are checked against that ledger (an
`acknowledge`, `reapply` or `accept` naming a step applied meanwhile is refused, as in a run started afterwards). Each
write transaction starts at READ COMMITTED whatever the session's isolation level. Each step is its own transaction:
execute the step's SQL as written (a leading byte-order mark apart, above), insert the ledger row and commit, so the
step's effect and its row stand or fall together (not with a `COMMIT` in the step, below). A step that fails anywhere
from its SQL to the commit (writing its ledger row or a deferred constraint included) is rolled back, then recorded as
a `failed` row in a transaction of its own, and `StepFailed` is raised from the database error; later steps do not
run, and the step is `pending` again. An `accept`ed step runs no SQL: an error writing its row propagates as it is. If
the failure cannot be recorded, nothing is recorded and a `CavernsError` is raised instead, from the step's own error.
That happens when the failed step was Caverns' own `ledger` step (`install` as a role that cannot create the schema), so
there is no ledger to record into, or when the `failed` row cannot be written (a read-only session). A connection that
cannot be used after a step failed (lost, usually) raises the driver's error and records nothing. A connection lost
while committing leaves it unknown to the client whether the step committed, but the step and its row stand or fall
together, so the next `preflight` reads the truth. The rows written are returned and logged. A release of the lock that
fails after the run succeeded (an error, or `pg_advisory_unlock` returning false) raises a `CavernsError` saying the run
completed and every ledger row it wrote is committed. So does a step that calls `pg_advisory_unlock_all()`: it drops
Caverns' lock, the rest of the run is not protected from other runners, and the run reports at its end that the lock was
not held.

*A step outside a transaction.* A step marked `-- caverns:no-transaction` runs differently: under the run's lock,
Caverns runs the statement with autocommit on, under `lock_timeout` as the session's setting, which is put back
afterwards, with autocommit switched off again whatever happens (a transaction the statement itself opened is rolled
back first); then writes the row (with its fingerprint when it is the run's last, and its acknowledgement) in a
transaction. Nothing can be rolled back: a step that fails leaves its partial effect (a failed `CREATE INDEX
CONCURRENTLY` leaves an invalid index), records a `failed` row and raises `StepFailed`, and Caverns logs a warning
naming every invalid index in the database (those in the watched schemas are in the failed row's fingerprint, which is
read after the partial effect). Drop each with `DROP INDEX CONCURRENTLY`, which is then drift from that fingerprint, and
apply the step again with `on_drift="warn"`. Give such a step a check: a crash between the statement and its row leaves
the effect without a row, which preflight then reads as `unknown` with a check and as `pending` without one; so does a
row that cannot be written (a runner role without the privilege on `caverns.acknowledgement`, or a connection lost after
the statement, say), which raises a `CavernsError` saying the step ran outside a transaction and its effect stands
without a row. The invalid-index warning is logged before the failure is recorded, so it appears even when that record
cannot be written. The guard and the acknowledgement apply as for any step, and a statement that cannot run inside a
transaction (`CREATE INDEX CONCURRENTLY`) is supported through the `-- caverns:no-transaction` marker.

*Waiting for Caverns' lock.* Every write (`install`, `apply`, `baseline`, `record_dump`, `register`, `unregister`,
`snapshot` and `delete` without `dry_run`) takes Caverns' one advisory lock: `apply`, `install` and `snapshot` at
session level for the whole call, the others for their one transaction. So a write waits for a whole run in progress,
an `apply` or `install` with nothing to do included. The lock is polled for: a try at once, then about every 0.1 s,
with no snapshot held between tries, so a `CREATE INDEX CONCURRENTLY` that the holder runs does not deadlock with a
waiter. The wait is not first come, first served. `statement_timeout` does not bound it; `lock_timeout` does. Reads
(`preflight`, `history`, `drift` and the epoch reads) take no lock. A v0.1.0 runner takes the same lock, but per step:
it cannot write while this release holds the lock, but this release can get the lock between two of its steps and read
its run as drift or a false `unknown`, its own reads are not protected either, and it waits in a blocked statement that
can deadlock. Upgrade every runner.

*Lock timeout.* `lock_timeout` is the seconds a run waits for Caverns' lock, once, before it reads anything, and then
the seconds each step's transaction waits for a lock its SQL needs: that transaction sets `lock_timeout` to it
(transaction-local, so the session's own setting is untouched afterwards), and the step's SQL runs under it. It is
`5.0` by default; a number from 0.001 s to 2147483.647 s (rounded to milliseconds; a smaller or larger one, NaN,
infinity or an int too large for a float is refused), else `ChangesetError`; `None` leaves the session's own
`lock_timeout` in force for both. A wait for Caverns' lock that times out (at least one try is made) raises
`CavernsError` naming the lock, with nothing written. A timeout inside a step fails the step like any other error:
rolled back, a `failed` row whose error is `55P03: <message>` and `StepFailed`, the step `pending` again. `install`
follows the same rule, with the fixed default; `baseline`, `register`, `unregister` and `delete` always use the default
too, and take no parameter.

*Search path.* A step's SQL and its check run under the connection's own `search_path`, which Caverns does not pin:
schema-qualify every object a step creates or touches, or the step builds in whatever schema the session's path
names first.

A run that writes ledger rows stores one fingerprint in `caverns.fingerprint` (below), in the transaction of
its last ledger row: the last planned step's transaction when that step writes a row, or, when a step fails,
the transaction that records its `failed` row (the database is then as the steps before it left it). If that
failure cannot be recorded, no fingerprint is. A run that writes nothing stores nothing, and neither does
`install`. The fingerprint covers the watched schemas (below). A run interrupted after earlier steps committed (a
lost connection, say) stores none, and the next `drift` shows those steps' changes in the watched schemas as drift
until the next fingerprint.
Before its first step, and only when the run has a step to write (after the guard, so a run that writes nothing is
never checked), `apply` compares the live database with the latest recorded fingerprint (the watched schemas plus
those the fingerprint covers, as `drift` does) in one read-only REPEATABLE READ transaction; it says nothing and records
nothing when no fingerprint is recorded or nothing differs. What `apply` does with a difference is the `on_drift`
argument:

| `on_drift` | Effect |
|---|---|
| `"refuse"` (default) | `DriftRefused` (a `CavernsError`), nothing written or run; `.fingerprint_version` is the ledger version of the fingerprint compared with and `.differences` a tuple of `Difference` values; the message lists the first five as `<change> <kind> <name>` and counts the rest |
| `"warn"` | one warning per difference through the `caverns_of_time.nozdormu` logger (`drift before applying changeset <name>: <change> <kind> <name>`), the drift is recorded in `caverns.drift` (below) and the run proceeds |

Any other value is a `ChangesetError`, checked before the database is read. The drift check is a read-only transaction
before the run's first step, not part of it: a change that something other than a Caverns writer makes between the
check and that step is not seen, and the run's fingerprint absorbs it unrecorded. The next `apply` therefore finds no drift left after a `warn` run.
`install` takes the same path for Caverns' own changeset; when the ledger table exists without its row (a
schema-only restore) it records its own step as `accepted` without running it, and logs a warning.

A `conflict`, `unknown` or `before_baseline` step refuses the whole run before anything is executed or written
(`PreflightRefused`, listing the steps) unless the caller acknowledges it:

| Argument | Allowed for | Effect |
|---|---|---|
| `reapply` | `conflict`, `before_baseline` | run the step's SQL, record a new `applied` row; an old row stays |
| `accept` | `conflict`, `unknown`, `before_baseline` | record an `accepted` row with the current checksum, run nothing |

Naming a step in any other status is a `PreflightRefused`; naming a label the changeset lacks, or one
label in both, is a `ChangesetError`. Preferred practice: add a new step rather than edit one that has
been applied.

**Statements a step cannot run.** Before anything is written or any step runs (pending steps' checks have run by
then), `apply` reads the SQL of each step it is about to run (pending or reapplied) and refuses the run with a
`ChangesetError` naming the step, and the statement's number when it has several, for:

- a `ROLLBACK` or `ABORT` of the step's transaction (`AND CHAIN` included): it would end that transaction and undo
  what the step did in it, while its row said `applied`. `ROLLBACK TO SAVEPOINT` and `ROLLBACK PREPARED` are not
  refused, and a step outside a transaction is not checked for this;
- `COPY ... FROM STDIN` or `TO STDOUT`, in any step: the data cannot pass through the driver's `execute`. Load the
  rows with `INSERT`, or use `COPY` with a server-side file.

An `accept`ed or already applied step is not checked, so a changeset holding one still loads, preflights and applies.
`chromie apply` reports the refusal and exits 2.

**`COMMIT` in a step.** `COMMIT`, `END`, `COMMIT AND CHAIN` and `BEGIN` in a transactional step are accepted
and not recommended. Murozond rates them `unknown` (transaction control), so `apply` runs such a step only when
`acknowledge` names it. `BEGIN` alone changes nothing: the step already runs in a transaction, and PostgreSQL only
warns. `COMMIT` (or `END`) ends that transaction, so the step is no longer one unit with its ledger row:

- what ran before it is committed and stays, whatever happens next. A later failure records a `failed` row, whose
  fingerprint includes what stayed, and the step is `pending` again (`unknown` when its check is already true): run
  again, it starts from its first statement, which may now fail (`relation ... already exists`);
- the statements after it form a transaction of their own, committed before the ledger row is written: when writing
  the row fails, their effect stays too. After `COMMIT AND CHAIN`, or `COMMIT` followed by `BEGIN`, they stay open
  instead and stand or fall with the row;
- the locks taken before it are released, and `SET LOCAL` settings end, among them the step's `lock_timeout`: the
  rest of the step, its ledger row and the fingerprint wait under the session's own (PostgreSQL's default, 0, does not
  bound the wait).

On psycopg2 a plain `COMMIT` or `END` costs more: unlike psycopg 3 it sends no new `BEGIN` afterwards, so unless the
step opens a transaction again (`AND CHAIN`, `BEGIN`), what Caverns writes for that step is not one transaction:

- the ledger row, archive, acknowledgement, drift record and fingerprint each commit on their own, and when a later one
  fails the earlier stay. The run raises `StepFailed` (`CavernsError` when the `failed` row cannot be written either),
  yet the `applied` row stays, preflight reads the step as `applied` and it does not run again;
- the fingerprint is read without the settings its capture pins (`search_path` among them). When this step is the last
  one the run writes, the stored fingerprint can therefore differ from every later reading (a `serial` column in a
  `public` table is enough), and the next `apply` with a step to write raises `DriftRefused` although nothing changed.
  Check that the listed differences are only these, then run that `apply` once with `on_drift="warn"`
  (`chromie apply --on-drift warn`): it records them in `caverns.drift` and stores a correct fingerprint (unless its
  last step again holds such a `COMMIT`). A run with nothing to write stores none, and a later step without `COMMIT`
  is refused like any other until then. `infinite.drift` reports the same false difference until a correct
  fingerprint is stored. The wrong one stays stored at its ledger version, the `warn` run included, so `timewalk` to
  that version reports the difference too.

Split such SQL into several steps instead: each commits with its own row. Refusing transaction control is proposed for
a later release (`ROADMAP.md`).

**Nozdormu, the guard.** Murozond (below) guards the SQL that `apply` is about to run. Every planned step whose SQL
runs, that is a `pending` step or one named in `reapply` (an `accept`ed step runs nothing and needs nothing), is
classified with `murozond.classify(step.sql)`; one that is not `safe` (`destructive`, `lock_hazard` or `unknown`)
refuses the whole run unless its label is in `acknowledge`, a collection of labels (a bare string is a
`ChangesetError`). The refusal is `GuardRefused`, a `PreflightRefused`, raised before anything is written or run:
`.statuses` and `.classifications` are parallel tuples, one entry per refused step, and the message lists each with
its risk and its findings' distinct reasons, `Murozond refuses the run for: 002_drop (destructive: DROP TABLE),
003_idx (lock_hazard: CREATE INDEX without CONCURRENTLY): name each in acknowledge to run it`. Caverns' own
changeset (`install`) is exempt, and `preflight` is unchanged: it takes no `acknowledge`, never refuses on risk and
returns the same `StepStatus`. The refusals come in this order, all before anything is written:

1. the status refusal: a `conflict`, `unknown` or `before_baseline` step not named in `reapply` or `accept`
   (`PreflightRefused`, exactly that type), and the `reapply` and `accept` argument errors;
2. a statement a step cannot run (`ChangesetError`, above);
3. an invalid `acknowledge` (`ChangesetError`; with several bad labels, the first of each kind in sorted label order,
   kinds in the order below): a label the changeset lacks (`changeset 'app' has no step 'x' to acknowledge`), a label
   whose step does not run in this apply, because it is `applied`, `accept`ed or otherwise not planned to run (`step
   'x' does not run in this apply: nothing to acknowledge`), and a label whose step is safe (`step 'x' is safe: nothing
   to acknowledge`). The check is strict, so a run that repeats an `acknowledge` after the step was applied is refused
   with the second message: pass only what the run needs;
4. Murozond's guard: `GuardRefused`;
5. drift: `DriftRefused`, unless `on_drift` is `"warn"` (below).

An acknowledged step is logged as a warning (`step <label> of changeset <name> runs acknowledged as <risk>`) before it
runs and recorded in `caverns.acknowledgement`: one row, in the transaction of the step's own ledger row, whether that
is its `applied` row or, when the step fails, its `failed` row (the failed attempt is acknowledged too).

**The acknowledgement table.** `caverns.acknowledgement`, created by the own step `acknowledgement`, holds one row per
acknowledged step that ran:

| Column | Holds |
|---|---|
| `version` | primary key; the ledger version of the step's `applied` or `failed` row (a foreign key to `caverns.ledger`) |
| `risk` | the step's risk: `destructive`, `lock_hazard` or `unknown` (a check; never `safe`) |
| `findings` | a non-empty JSON array of `{"risk", "statement", "reason"}`, one per Murozond finding of the step (a check) |
| `recorded_at` | `timestamptz`, default `clock_timestamp()` |

It is append-only like the ledger: triggers reject UPDATE, DELETE and TRUNCATE (through `caverns.append_only()`, the
generic trigger function the step creates and revokes from `PUBLIC` itself). It holds the classification, never the SQL.
**Upgrade:** run `install()` once after upgrading, as the schema's owner; it applies `acknowledgement`. Until then
`preflight`, `apply` and `baseline` raise `LedgerNotInstalled` (the own changeset is not fully applied), so a runner
role cannot apply either: grant it the privilege above on `caverns.acknowledgement` after `install`.

**The drift table.** `caverns.drift`, created by the own step `drift`, holds one row per run that proceeded past drift
(`on_drift="warn"` and at least one difference):

| Column | Holds |
|---|---|
| `version` | primary key; the ledger version of the run's first written row, whatever its outcome (`applied`, `accepted` or `failed`; a foreign key to `caverns.ledger`) |
| `fingerprint_version` | the ledger version of the fingerprint the live schema was compared with (a foreign key to `caverns.fingerprint`) |
| `schemas` | the schemas compared (`text[]`) |
| `differences` | a non-empty JSON array of `{"kind", "name", "change"}`, one per difference, in `Difference` order (a check) |
| `recorded_at` | `timestamptz`, default `clock_timestamp()` |

The row is written in the transaction of the run's first ledger row, so a run that writes no row records none. A
refused run writes nothing. The table is append-only like the ledger: triggers reject UPDATE, DELETE and TRUNCATE (through
`caverns.append_only()`). No function or command reads it in this release: query the table. **Upgrade:** run
`install()` once after upgrading, as the schema's owner; it applies `drift`. Until then `preflight`, `apply` and
`baseline` raise `LedgerNotInstalled`, and a runner role needs the grant above on `caverns.drift`. **`apply` now
refuses on drift by default:** a consumer whose runs used to pass with drift only logged must pass
`on_drift="warn"` once to accept it (the run's fingerprint then absorbs the drift), or remove the drift.

**The step archive.** `caverns.step_archive`, created by the own step `archive`, keeps the SQL of every step a ledger
row records, keyed by the step's checksum: `checksum` (primary key, 64 lowercase hex digits, a check), `sql` and
`recorded_at` (`timestamptz`, default `clock_timestamp()`). A row is written in the transaction of the step's ledger
row for every outcome (`applied`, `accepted`, `failed`, `baseline`), with `ON CONFLICT DO NOTHING`: a checksum already
archived stays as it was, so the table holds each distinct step once. The step's check SQL is not archived. Steps
recorded before the table existed are not backfilled, and the own steps before `archive` are not archived (the table
did not exist when they ran). It is append-only like the ledger (triggers reject UPDATE, DELETE and TRUNCATE through
`caverns.append_only()`) and revoked from `PUBLIC`. **The SQL is kept for good and stored as it is, with no
redaction: a step's SQL must not carry secrets**; `show` and `chromie show` print it as stored. `timewalk` and `show`
read it (below); nothing else does: query the table. **Upgrade:** run
`install()` once after upgrading, as the schema's owner; it applies `archive`. Until then `preflight`, `apply` and
`baseline` raise `LedgerNotInstalled`, and a runner role needs the grant above on `caverns.step_archive`.

**Nozdormu, baseline.** `baseline(connection, changeset, *, through=None, schemas=None, dump=None)` adopts a database
that already holds a changeset's effects. It writes one `baseline` row per step from the first through the `through` step (default the last), in
changeset order, each with its own step's checksum and the same fingerprint hash, and executes nothing; from
then on every step up to and including `through` is `applied`, the later ones follow the normal rules, and a
step added before `through` later is `before_baseline`. It runs in one transaction under the advisory lock and is refused (`BaselineRefused`) when the changeset already has any ledger row.
The fingerprint is the hash of Infinite's fingerprint (below) of the given schemas; without `schemas` it
covers every schema except `pg_*`, `information_schema` and `caverns`, never an earlier baseline's set. A
named schema that does not exist is refused. The baseline also stores the fingerprint in
`caverns.fingerprint`, in the same transaction, once, at the version of the last baseline row (the `through`
step's), which makes its schemas the watched schemas.

**The baseline dump.** `dump` is a `pathlib.Path` (a bare `str`, or anything else, is a `ChangesetError`) to a
plain-format, schema-only `pg_dump` file, which Timewalking restores to rebuild the database as it was at the baseline.
Recommended: `pg_dump --schema-only --no-owner --no-privileges --no-subscriptions --exclude-schema=caverns
--format=plain`. The file is read and scanned, before anything is written, with the lexer Murozond uses; the `\restrict`
and `\unrestrict` lines `pg_dump` 18 writes (a whole line, `\restrict KEY`) are the only psql commands accepted, and
they are not part of what a restore runs (such a line inside a quote, a dollar quote or a comment, a function body for
example, stays). `BaselineRefused`, naming the file's name and never its text, when the file cannot be read, is a
custom-format dump (`PGDMP`) or is not UTF-8, or when a statement is data (`COPY`, `INSERT`), `CREATE SUBSCRIPTION`,
`CREATE USER MAPPING` or `ALTER USER MAPPING`, `CREATE SCHEMA caverns`, a switch of role (`SET [SESSION | LOCAL] ROLE`,
`SET [SESSION | LOCAL] SESSION AUTHORIZATION`, `RESET ROLE`, `RESET SESSION AUTHORIZATION`, and the generic `SET
[SESSION | LOCAL] session_authorization` with the setting's name a word or a quoted identifier such as `"role"`: the
restore would run as another role, so `pg_dump --use-set-session-authorization` is not supported; the scan reads
statements, so a `set_config('role', ...)` call is not caught, and `pg_dump` never writes one), a statement that ends
the restore's transaction (`COMMIT`, `END`, `ROLLBACK`, `ABORT`, `PREPARE TRANSACTION`: what ran before it would stay
when the restore fails; `ROLLBACK TO` a savepoint, `SAVEPOINT`, `RELEASE` and `BEGIN` pass, as do `COMMIT PREPARED` and
`ROLLBACK PREPARED`, which PostgreSQL itself rejects inside a transaction), any other psql `\` command, or an
unterminated quote or comment; each is listed with its statement's number (`statement 12: COPY (data)`). The check runs
when a dump is loaded (`baseline`, its dry run, `record_dump`). A dump that v0.1.0 already stored cannot be replaced, so
`timewalk` restores it as before: when such a dump ends its own transaction, what ran before that point stays after a
failure.
Until `install()` has applied every own step, `schema_dump` included, `baseline` raises `LedgerNotInstalled` (with or
without a dump), as for any own step; nothing is written. Without `dump` the baseline behaves as before.

`caverns.schema_dump`, created by the own step `schema_dump`, holds the dump: `version` (primary key, references
`caverns.ledger`), `dump` (the file's text verbatim, restrict lines and line endings included), `checksum` (SHA-256
hex of its UTF-8 bytes, 64 lowercase hex digits, a check), `recorded_at` (default `clock_timestamp()`) and
`recorded_by` (default `current_user`). It is written in the baseline's transaction, at the last baseline row's version.
It is append-only like the ledger (triggers reject UPDATE, DELETE and TRUNCATE through `caverns.append_only()`) and
revoked from `PUBLIC`. **A dump is kept for good and stored as it is, with no redaction: it must not carry secrets**
(for example a default value, a comment or a function body that holds one); only the schema's owner and the roles
granted `SELECT` on the table can read it. **Upgrade:** run `install()` once after upgrading, as the schema's owner;
a runner role needs `SELECT, INSERT` on `caverns.schema_dump` (the grants above). `timewalk` reads the table
(below) and `record_dump` attaches a dump to a baseline taken without one; nothing else reads it: query it.

**Infinite, the fingerprint.** `infinite.fingerprint(connection, *, schemas=None)` reads the shape of a
database's schemas from the system catalogs, in one read-only REPEATABLE READ transaction that writes nothing and
is always rolled back, with `search_path` pinned to `pg_catalog` so that type, default and definition texts print the
same whatever the session's path, and with the settings that shape how a catalog prints a definition pinned for the
transaction (the caller's session is untouched): `TimeZone` `UTC`, `IntervalStyle` `postgres`, `extra_float_digits` 1,
`bytea_output` `hex`, `DateStyle` `ISO, MDY`, `lc_monetary` `C`, `quote_all_identifiers` `off` and
`standard_conforming_strings` `on`. A hash does not depend on the session that took it, and a hash recorded under
default settings is unchanged.

*One consistent view.* The rows that the fingerprint, `drift` and `apply`'s drift check select, the catalogs'
included, come from one snapshot, so another session's commit does not mix two states. Two limits. PostgreSQL's catalog functions
(`pg_get_indexdef`, `pg_get_constraintdef`, `pg_get_viewdef`, `format_type`, `to_regclass` and their like) follow the
newest catalogs, not the snapshot: a schema change that commits during the read can still show in a name or a
definition, leave a definition empty, or fail the read with the driver's error. And a fingerprint captured inside a
write transaction (`apply`'s run, `baseline`) stays READ COMMITTED: that transaction has already taken the advisory
lock or run the step.

The document is keyed by schema, then by kind, then by object name; every schema
named appears with all ten kinds, empty when it holds none, so an empty or dropped schema is visible:

| Kind | Key | Value |
|---|---|---|
| `table` | `<table>` | `{"kind": "r" \| "p" \| "f"}`: ordinary, partitioned or foreign |
| `column` | `<table>.<column>` | `{"type", "not_null", "default", "generated", "identity", "collation"}`: `format_type`; a boolean; the default expression or null; the generation expression or null; `"always"`, `"by default"` or null; the collation name when it differs from the type's default, else null. Columns of tables only |
| `index` | `<index>` | `pg_get_indexdef` |
| `constraint` | `<table>.<constraint>` | `pg_get_constraintdef`; table constraints of the kinds check, foreign key, primary key, unique and exclusion (a `NOT NULL` is the column's `not_null`) |
| `view` | `<view>` | `{"kind": "v" \| "m", "definition": pg_get_viewdef}`: view or materialized view; a view's shape is its definition |
| `function` | `<name>(<identity arguments>)` | `pg_get_functiondef`; functions and procedures |
| `trigger` | `<table>.<trigger>` | `{"definition", "enabled"}`: `pg_get_triggerdef`; `"origin"`, `"disabled"`, `"replica"` or `"always"`. User triggers on any relation (a constraint trigger included); the internal triggers of a foreign key are left out |
| `row_security` | `<table>` | `{"enabled", "forced"}`: booleans. Only a table (ordinary or partitioned) with either flag set has an entry |
| `policy` | `<table>.<policy>` | `{"command", "permissive", "roles", "using", "with_check"}`: `"all"`, `"select"`, `"insert"`, `"update"` or `"delete"`; a boolean; the sorted role names (`"public"` for PUBLIC); `pg_get_expr` of the USING and WITH CHECK expressions or null |
| `enum` | `<type>` | the type's labels, in sort order (a list) |

An object that belongs to an extension is left out (an extension's table takes its indexes, constraints, triggers
and policies with it). Not covered:

- data: rows, sequence values and a materialized view's contents;
- sequences; types other than enums (domains and their constraints, composite types; a new range type shows only by
  its constructor functions); aggregates, operators, collations, text search objects and extended statistics;
- grants, default privileges, ownership, comments, database and role settings;
- partition keys and bounds, which tables are partitions, and inheritance;
- a table's column order;
- view options (`security_invoker`, `security_barrier`), rules and event triggers;
- a table's storage options (an index's are covered by its definition), `UNLOGGED`, replica identity, clustering,
  and a column's storage, statistics and compression;
- the tablespace of a table or an index;
- whether a `NOT NULL` constraint is validated or `NO INHERIT`, its name, and whether an index is valid;
- extensions themselves, publications, foreign servers and foreign table options;
- a schema itself: an empty one that is created or dropped shows no difference in `drift`, though without a baseline
  it changes the `fingerprint()` hash.

A fingerprint recorded by an earlier release holds fewer kinds
(the last four above were added later): `compare` compares a schema the recorded document holds on the kinds that
entry holds, so such a fingerprint reports no drift for the newer kinds, and the next fingerprint recorded covers all
ten; a schema the recorded document lacks is compared on every kind. The hash is the
SHA-256 of the document's canonical JSON (sorted keys, no whitespace). Without `schemas` the fingerprint covers
the watched schemas (below); the result's `schemas` are sorted and unique.

**Watched schemas.** The schemas that `apply` fingerprints, `infinite.fingerprint` reads by default and
`drift` compares are those of the fingerprint recorded with the latest `baseline` ledger row, of any
changeset: the watched set is database-wide, and a later baseline of another changeset replaces it. Without
a baseline they are every schema except `pg_*`, `information_schema` and `caverns`, read again each time, so a
schema created later is watched from then on. A `baseline` without `schemas` takes that default, never the
set before it. `apply`'s signature has no schema argument. The fingerprint `apply` records covers the watched
schemas, the database as it now is; `drift` and `apply`'s pre-run drift check compare the watched schemas plus those of
the latest fingerprint (below), so a schema dropped since shows as removed, with or without a baseline.

**Infinite, drift.** `infinite.drift(connection, changeset=None, *, schemas=None)` compares the live schemas with
the latest row of `caverns.fingerprint` and writes nothing. It reads in read-only transactions: with a
`changeset`, `preflight` runs first in its own, then one transaction reads the fingerprint, runs the checks and
reads the catalogs, in REPEATABLE READ (one consistent view, above). The reference is always the latest fingerprint,
whatever baseline it came from. The compared schemas are the watched schemas plus those of the latest fingerprint,
narrowed by `schemas` (one that is in neither is a `ChangesetError`; a dropped one is accepted and shows its objects as
removed); the recorded document is restricted to them and the live document of them is read. Each object only in the
live one is `added`, only in the recorded one `removed`, and in both with another value `changed`, one `Difference(kind,
name, change)` each, sorted by schema, kind and key; `name` is `<schema>.<key>`, for example `public.users.nickname` or
`public.touch_updated()`. A watched schema the fingerprint lacks (created since) shows all its objects as added; a
dropped one, as removed, with or without a baseline. With a `changeset`, a step the ledger records as `applied` whose
check is now false is a disagreement between the ledger and the database, returned as its `StepStatus`; a step without a
check, or `unknown`, never is. The checks run before the catalogs are read, with the session's `search_path`. `drift`
takes no lock, and a run records its fingerprint at its last row: during another runner's `apply`, the changes of the
steps already committed show as drift. Under PostgreSQL's MVCC rules, a `TRUNCATE` or a table rewrite that another
session commits after the read started can make that table look empty to a step's check in `drift` and `preflight`, so
the check's answer can be wrong for that call.

**The fingerprint table.** `caverns.fingerprint`, created by the own step `fingerprint`, holds one row per
apply run that writes ledger rows and per baseline:

| Column | Holds |
|---|---|
| `version` | primary key; the ledger version of the run's last row (a foreign key to `caverns.ledger`) |
| `schemas` | the schemas read (`text[]`, sorted) |
| `document` | the fingerprint's document (`jsonb`) |
| `hash` | its SHA-256 (64 lower-case hex digits) |
| `recorded_at` | `clock_timestamp()` at insert |
| `server_version` | the server's `server_version_num` when the fingerprint was read (`integer`, positive; added by the own step `fingerprint_server`; null for a row recorded before it). It sits beside the hash, not in it |

It is append-only like the ledger: triggers reject UPDATE, DELETE and TRUNCATE. Truncating the ledger is also
refused, by the foreign key, unless it cascades, and then by the ledger's trigger.

**Murozond, the classifier.** `murozond.classify(sql)` reads SQL text and returns a `Classification`: the worst
`Risk` found (`destructive` > `lock_hazard` > `unknown` > `safe`) and a `Finding(risk, statement, reason)` for each
risky statement or `ALTER TABLE` action, in statement order. `statement` is 1-based among the non-empty statements;
`reason` is fixed keyword text (`DROP TABLE`, `ALTER COLUMN TYPE`), never text copied from the SQL, so a finding
cannot leak a literal. A safe statement adds no finding; SQL with no statement at all (only comments, whitespace
and semicolons) is `unknown` ("no statement"). It runs nothing, takes no connection and reads keywords, not a
parse tree: a lexer skips comments (`--` to the next newline or carriage return, nested `/* */`) and reads `'...'`,
`E'...'`, dollar-quoted strings and quoted identifiers (`U&"..."` is one, kept as written, so never a plain name),
splits statements on the `;` outside parentheses and outside a `BEGIN ATOMIC ... END` body, read
only in a statement that starts `CREATE [OR REPLACE] FUNCTION` or `PROCEDURE` and closed at the `END` that follows a `;`
(or `ATOMIC` itself), so a `case` or `end` label does not count, and splits `ALTER TABLE` actions on the
commas outside parentheses and `[ ]`. Whitespace is PostgreSQL's six characters (space, tab, newline, carriage return, form feed,
vertical tab); every non-ASCII character is an identifier character, and keywords and unquoted names fold ASCII letters
only (`ä` is not `Ä`, a keyword spelled with `ı` or `ſ` is no keyword); strings split by a newline (`'a'` newline
`'b'`) are joined into one. A string is read as under `standard_conforming_strings = on`. An unterminated quote or
comment, and a psql `\` command, make their statement `unknown`. Function and procedure bodies are strings and are not read.

| Risk | Statements |
|---|---|
| `destructive` | every `DROP` (`IF EXISTS`, `DROP INDEX` and `DROP OWNED` included); `ALTER TABLE ... DROP [COLUMN]` and `DROP CONSTRAINT` (a column's `DROP DEFAULT`, `DROP NOT NULL`, `DROP EXPRESSION` and `DROP IDENTITY` are not); an `ALTER` of another object with a `DROP` action; `TRUNCATE`; `DELETE`; a `MERGE` with a `DELETE`; a `COPY` of a `DELETE` or `MERGE` query (`COPY (DELETE ... RETURNING ...) TO ...`); a `CREATE TABLE ... AS` whose `WITH` holds a `DELETE` query or a `MERGE` with a `DELETE` action |
| `lock_hazard` | `CREATE [UNIQUE] INDEX` without `CONCURRENTLY`; `ADD CONSTRAINT` and `ADD NOT NULL` (PostgreSQL 18) without `NOT VALID` (`PRIMARY KEY` or `UNIQUE ... USING INDEX` is rated `safe`; for nullable columns see Known limitations); `ALTER COLUMN ... TYPE` and `SET DATA TYPE`; `SET NOT NULL`; `REINDEX` (also with `CONCURRENTLY` turned off in its option list: only no value, `true`, `on`, `1` or those as a string leave it on) and `REFRESH MATERIALIZED VIEW` without `CONCURRENTLY` (a `.concurrently` name is not the keyword); `VACUUM FULL`; `CLUSTER`; `LOCK`; `SET TABLESPACE`; `SET LOGGED` and `SET UNLOGGED`; `ATTACH PARTITION`; `DETACH PARTITION` without `CONCURRENTLY`; `ADD COLUMN` with an inline `PRIMARY KEY`, `UNIQUE` or `GENERATED ... STORED` |
| `unknown` | `DO`, `CALL`, `EXECUTE`, `SELECT`, `WITH`, `MERGE` without a `DELETE`, other `VACUUM`, `COPY ... PROGRAM` (runs a shell command on the server), transaction control, a statement that does not start with a word or starts with any other keyword, and a statement the lexer cannot read to its end |
| `safe` | `INSERT`, `UPDATE`, `COPY` otherwise, `GRANT`, `REVOKE`, `COMMENT`, `SET`, `RESET`, `ANALYZE`; every other `CREATE`, including `CREATE [OR REPLACE] FUNCTION` and `PROCEDURE`; every other `ALTER`, such as a rename, an owner change, `VALIDATE CONSTRAINT`, `SET (...)` and `SET ACCESS METHOD` |

A table created earlier in the same SQL (`CREATE [TEMP|UNLOGGED|FOREIGN] TABLE`; `IF NOT EXISTS` does not count, as
it may find an old table with data) is new and empty, so a later
`CREATE INDEX` on it and any later `ALTER TABLE` of it are `safe` until an `ALTER ... RENAME TO`, a `SET SCHEMA` (of
any object) or a `SET` or `RESET` statement in the SQL, which may put an old table under a created name or change what a
name refers to, ends the exemption; an `ALTER TABLE ... INHERIT name` ends the exemption of `name` (it becomes a
child of an old table), and a name followed by `UESCAPE` is never matched (its escape character may differ), so it
is never exempt. An `ATTACH PARTITION` is the exception: it is a `lock_hazard` even on a created
table, and it ends that table's exemption (the partition attached is an old table). Names are compared as written, an
unquoted name folded to lower case: `t` and `public.t` are different tables, so `public.t` after `CREATE TABLE t` is
flagged.

`apply` uses `classify` as its guard (see "Nozdormu, the guard" above); the classifier itself never refuses anything.

**Epochs, the registry.** Epochs are snapshots of opted-in tables, taken under a name and tagged with the ledger
version; the opt-in registry is `caverns.epoch_table`. `register(connection, schema, table, *,
key=None)` opts a table in, `unregister(connection, schema, table)` opts it out and `tracked(connection)` lists the
registry. A table is named by its exact PostgreSQL schema and table name: case-sensitive, never quoted or
folded by Caverns (PostgreSQL does the quoting), so `Odd Table` is that name and `odd table` another. The key is
the column list that identifies a row: by default the table's primary key in index order (its key columns only:
the `INCLUDE` columns of `PRIMARY KEY (a) INCLUDE (b)` are not part of the key, so it is `(a)`), else the columns
passed, in the order passed. `register` runs in one transaction under the advisory lock and refuses a table
that does not exist or is not a table (a view is not one), a key column the table lacks (a dropped column
included) and, without a `key`, a table with no primary key. Registering the same key again writes nothing and
returns the stored row; another key replaces the stored one (the row's time and user are the change's) and logs a
warning through the `caverns_of_time.epochs` logger. `unregister` deletes the registry row only: the epochs
already taken keep the table's rows. The registry is mutable configuration, so it has no trigger.

**Epochs, snapshot.** `snapshot(connection, name, *, lock_timeout=5.0, max_bytes=1073741824)` copies every registered table into one new epoch: a row of
`caverns.epoch` (the name, the latest ledger version, the time, the user, the Caverns version), a row of
`epoch_source` per table (its key, its `columns` as a JSON list of name and type in column order, its row count) and
a row of `epoch_row` per source row (the key as a JSON object of the key columns' values, the row as `to_jsonb`
of it). It takes Caverns' advisory lock at session level and commits, reads the registry in a short read-only
transaction, then opens a REPEATABLE READ transaction that first locks every registered table `ACCESS SHARE`
(`LOCK TABLE`, ordered by schema and table; partitions and inheritance children with their parent) and only then
reads. The transaction's snapshot is taken by its first ordinary statement (`SET TRANSACTION`, `SET LOCAL` and
`LOCK TABLE` take none), so it is taken after every lock is held and all tables are read in one consistent view: a
`TRUNCATE`, a table rename or a column drop that commits before the lock is granted is what the epoch holds, and one
that comes later waits until the snapshot ends. A role needs `SELECT` on each registered table as a whole (and
`USAGE` on its schema): a role with column-level grants only is refused (`42501`). The advisory lock is released when
the call ends. The epoch name
follows the label rules and is unique for good: a deleted epoch keeps its name. A refusal rolls everything back,
so nothing is written: no registered table, a name taken, a registered table or key column that no longer exists,
a key with duplicates or with nulls (nulls are checked first, so two rows with a null key report nulls, not duplicates;
only a key column's own null counts: an array key holding a null element is a valid key). Four more refusals come
before any row is copied, after every registered table and key column is found (the epoch's catalog row is
inserted first and rolled back with the rest). **Row-level security:** a table with row-level security is refused
(`EpochRefused`, naming the table and the role) unless the current role is a superuser, has `BYPASSRLS`, or owns the
table and the table has no `FORCE ROW LEVEL SECURITY`, because a copy would hold only the rows the role can see;
`row_security` is also set `off` in the snapshot's transaction, so PostgreSQL raises an error instead of filtering
if a policy applies anyway. **Size:** the `pg_table_size` of the registered tables, each with its partitions and
inheritance children at any depth, whose rows the copy reads too (a relation counts once per registered table, so a
child registered beside its parent counts for both, as it is copied twice; a partition pending detach and another
session's temporary child are not read, so they and what is below them are not counted), is logged at INFO
(`snapshot NAME: about N bytes in M tables`); above `max_bytes` (default 1 GiB, a positive integer, `None` for no
limit; anything else is a `ChangesetError`) the snapshot is refused (`EpochRefused`).
The estimate is the tables' size on disk, not the size of the copy, which `jsonb` can make larger or smaller.
**Key size:** the largest `epoch_row` primary-key entry a table would need (its key as stored, the schema and table
names, the epoch, an index entry header and an alignment allowance) must fit the btree entry limit derived from the
server's `block_size` (2,704 bytes on 8 kB pages); a longer key is refused with the table named, where the copy would
otherwise fail with the driver's own error. The size is measured uncompressed, so the check is conservative: a long
but compressible key that an index could have stored compressed is refused too. Declare a shorter key. Checking it
reads each table once more, streaming (it does not hold the rows). **Values:** `to_jsonb` cannot store every value a
`json` column can hold, in the column itself or nested in an array or a composite: a `\u0000` escape, a lone surrogate
or a number beyond `numeric`'s range; and a virtual generated column whose expression fails on a row cannot be read.
The same read finds it, and only then is each column of that table read alone to name the first that fails:
`EpochRefused` with the table, the column and the SQLSTATE (correct the value, or unregister the table). The message
leaves out the server's text, which can quote the value; it is in the driver's error, the `__cause__`, as are DETAIL
and CONTEXT, which can quote the row. If no column fails alone, the driver's error is raised. A value whose JSON text
would pass 256 MB (a `bytea` of about 128 MB, say) also raises the driver's error (`54000`). The copy of a table is one
statement PostgreSQL composes (hard rule 3): `format` quotes the schema and table names and the key as literals from a
template bound as a value, never built in
Python. A value's type is not in the row: JSON holds numbers, strings, booleans, nulls, arrays and objects, so
read a value's type from the epoch's `columns` (`Column.type`, printed by `format_type` with the search path
pinned to `pg_catalog`, so a user type is schema-qualified). The values are printed under settings the snapshot
pins for its transaction, so an epoch does not depend on the session that took it: `TimeZone` `UTC` (a timestamptz
ends `+00:00`), `IntervalStyle` `postgres`, `extra_float_digits` 1, `bytea_output` `hex`, `DateStyle` `ISO, MDY` and
`lc_monetary` `C`; the caller's own settings are untouched afterwards. If releasing the advisory lock fails
after the epoch is committed (an error, or `pg_advisory_unlock` returns false because the session did not hold the
lock), `snapshot` raises a `CavernsError` instead of returning: "epoch 'nightly' was committed, but releasing Caverns'
advisory lock failed (<reason>): Caverns needs a direct connection or a session-mode pooler, not a transaction-mode
one". The epoch is committed and stands. The session-level lock needs a connection that stays one session: connect
directly or through a session-mode pooler. `lock_timeout` (as for `apply`: seconds, default `5.0`, `None` keeps the
session's own) bounds the wait for Caverns' advisory lock, where a timeout raises `CavernsError`, and, set at the
start of the REPEATABLE READ transaction, the wait for each source table's lock (each on its own, not their sum): a
timeout there rolls the copy back and raises the driver's own error (SQLSTATE `55P03`), untranslated. A registered
name that is no longer a table is refused as not existing. **The cost of the long transaction:** the
copy is one REPEATABLE READ transaction for as long as the copy takes, so it holds back vacuum's horizon (dead rows
the whole database produces meanwhile are not reclaimed) and holds an `AccessShare` lock on every registered
table, so a schema change on any of them that needs `ACCESS EXCLUSIVE` (most `ALTER TABLE` forms, a table rename,
`DROP TABLE`, `TRUNCATE`) waits from the start of the snapshot to its end, and later queries on that table queue
behind the waiting change. Schedule a large snapshot for a quiet period; copying in batches is not supported yet. `catalog(connection, *, limit=None)` lists the epochs
newest first, deleted ones included, each with its tables.

**Epochs, as of.** `as_of(connection, epoch, schema, table, *, limit=None)` reads one table of an epoch back: the
epoch, the table's entry in it and its rows ordered by the key columns in their declared order (an integer key
sorts as a number, so 2 comes before 10), at most `limit`. The columns are the epoch's own, in the order they had
then, whatever the live table has become; each row is a dict of the values as JSON holds them (their SQL types are
the epoch's `Column.type`). It reads in one read-only REPEATABLE READ transaction (one consistent view: a `delete`
committed meanwhile does not show) and writes nothing. A deleted epoch is refused, and so is a table
the epoch does not hold (one registered after it was taken included).

**Epochs, diff.** `diff(connection, old, new, *, tables=None)` compares two epochs, by default every table either one
holds, else the `(schema, table)` pairs of `tables`. A table in one epoch only is reported as added (only in the new
epoch) or removed (only in the old), its rows not listed. A table in both is compared on the columns both epochs
have: its rows are matched by the declared key and listed as added or removed (their keys) or changed (the key and
the old and new values of the columns that differ, in column order); values are compared as JSON holds them, so a
column whose type changed counts as changed in a row only when its JSON value differs (`int` to `bigint` does not,
`text` `'7'` to `int` 7 does). A column added, removed or of another type (its two types as `format_type` prints
them) is reported as a column change, and a row that differs only in an added or a removed column is not a changed
row. A table whose key differs between the epochs, in a column name or in a key column's type, is refused
(`EpochRefused`, naming the table and both keys with their types, `(id integer)` and `(id text)`): leave it out with
`tables`. A table that does not differ is left out of the result. It reads in one read-only REPEATABLE READ
transaction (one consistent view, as `as_of`), writes nothing and ignores the live tables; a deleted epoch is refused.
Rows come back ordered by the key columns in their declared order, as in `as_of`.

**Epochs, retention.** Nothing is pruned automatically: every epoch is kept until it is deleted by name, and a
snapshot never deletes. `delete(connection, names)` deletes the epochs called *names*: for each it writes a tombstone
in `caverns.epoch_deletion` (the time, the user, the Caverns version), then deletes the epoch's `epoch_row` rows,
which the table's trigger allows only after the tombstone. The catalog row and the `epoch_source` rows stay, so
`catalog` and `chromie epochs` still list the epoch with its deletion time and its table sizes, and the name stays
taken for good (`snapshot` refuses it; `as_of` and `diff` refuse the epoch). It is all or nothing: one transaction
under the advisory lock resolves every name first, so an unknown or an already deleted name deletes nothing.
`delete(connection, names, dry_run=True)` validates and resolves the names the same way (same errors) in one
read-only transaction without the lock and returns the epochs that would be deleted, newest first, with `deleted_at`
None: nothing is written. A deletion is a tombstone, not a ledger row: the ledger is the schema timeline that `preflight` and Timewalking read.

**The epoch tables.** Created by the own step `epochs`, all in schema `caverns`:

| Table | Holds | Rule |
|---|---|---|
| `epoch_table` | the registry: `schema_name`, `table_name`, `key` (`text[]`, not empty), `registered_at`, `registered_by`; primary key (`schema_name`, `table_name`) | mutable, no trigger |
| `epoch` | the catalog: `epoch` (identity), `name` (unique), `ledger_version` (a foreign key to `caverns.ledger`), `taken_at`, `taken_by`, `caverns_version` | triggers reject UPDATE, DELETE and TRUNCATE |
| `epoch_source` | one row per table per epoch: `epoch`, `schema_name`, `table_name`, `key` (`text[]`), `columns` (`jsonb`), `row_count`; primary key (`epoch`, `schema_name`, `table_name`) | triggers reject UPDATE, DELETE and TRUNCATE |
| `epoch_row` | one row per source row: `epoch`, `schema_name`, `table_name`, `key` (`jsonb`), `row` (`jsonb`); primary key (`epoch`, `schema_name`, `table_name`, `key`); a deferred foreign key to `epoch_source` | triggers reject UPDATE and TRUNCATE, and DELETE unless the epoch has a tombstone |
| `epoch_deletion` | the tombstones: `epoch` (primary key, a foreign key to `epoch`), `deleted_at`, `deleted_by`, `caverns_version` | triggers reject UPDATE, DELETE and TRUNCATE |

Truncating `epoch` or `epoch_source` is also refused by the foreign keys unless it cascades, and then by the
triggers. `snapshot` writes the catalog, the sources and the rows; `delete` writes the tombstones and deletes the
rows of the epochs it deletes: nothing else updates or deletes in these tables.

**Timewalking.** `timewalk(source, scratch, version, *, changesets=()) -> Timewalk` rebuilds the schema as it was at
ledger `version` in a scratch database: it restores the baseline's dump there, then replays the steps recorded after it.
Two connections, both DB-API 2.0 with autocommit off (the same guard as every function): `source`, the database that
holds the ledger, is only read, in one read-only REPEATABLE READ transaction (one consistent view; it takes no
lock); `scratch` is an empty database **the consumer creates and drops**, Caverns never does. `version` is a positive
integer (a bool, a float or a string is a `ChangesetError`); `changesets` is a collection of `Changeset` values (a bare
`Changeset`, a string, `None` or a non-`Changeset` inside is a `ChangesetError`).

*What runs.* The latest dump at or before `version` (at ledger version D, `Timewalk.dump_version`) is restored in one
transaction on the scratch database. A dump sets session settings (`pg_dump` empties `search_path`); each setting a user
can set that differs afterwards, and the session user and role, is set back before the commit. Then every ledger row
with a version above D through `version` is read in version order: an `applied` row of a consumer's changeset is
replayed, one transaction per step (a step that is not `transactional`, see the model, in autocommit, restored
afterwards), with the SQL the step archive holds for its checksum (`Replayed.source` is `"archive"`), else the SQL of
the step of a supplied changeset with the same checksum (`"changeset"`: the way to replay a row recorded before the
archive existed). Rows at or before D are neither replayed nor listed. Skipped, and listed in `Timewalk.skipped` with
the reason: a `failed` row (`"failed"`: it did not take effect), an `accepted` row (`"accepted"`: its effect was there
without Caverns running it, so replaying it could not rebuild what the dump lacks) and Caverns' own changeset
(`"caverns"`: its tables are not part of a consumer's schema). The strings are the constants `SOURCE_ARCHIVE`,
`SOURCE_CHANGESET`, `SKIPPED_FAILED`, `SKIPPED_ACCEPTED` and `SKIPPED_CAVERNS` (and `DUMP_LABEL`, the
`TimewalkFailed.label` of the dump's restore), all public in `caverns_of_time.timewalking`.

*Session settings.* The CLI gives each run a session of its own; the replay assumes that, so each run of it starts with
the scratch session's settings: after each row that has a fingerprint (the last row of its run, a `skipped` one too)
what a step changed is set back, in a transaction of its own: `session_authorization`, `role`, then every setting
`pg_settings` lets a user or superuser set, except `transaction_isolation`, `transaction_read_only`,
`transaction_deferrable` and `temp_buffers` (PostgreSQL refuses to change it once the session used a temporary table,
and it shapes no schema). Within a run settings carry over, as they did live. A reset the database rejects (for example
a run that renamed the role the scratch session runs as) is a `TimewalkFailed` at that row. A `version` inside a run
compares nothing and leaves the run's settings on the scratch session, as a failed step does. Limitations:

- A run that stored no fingerprint (for example after a lost connection) is not seen to end: its settings carry into
  the next run.
- A setting `pg_settings` does not list when the timewalk starts carries over: a custom one (`app.x`), or one of a
  library the scratch session has not loaded yet (`plpgsql.variable_conflict`).
- `temp_buffers`, temporary tables and prepared statements a step left stay for the later runs.
- Runs applied on one connection (a library caller of `apply`) where a later run relied on an earlier run's `SET`
  rebuild differently, usually shown as differences or a `TimewalkFailed`. Way out: set the value on the scratch session
  and commit it before `timewalk` (an uncommitted `SET` is rolled back), since that is the state restored.
- A step that changes a session default (`ALTER ROLE ... SET`, `ALTER DATABASE ... SET`) reaches the next live session
  but not the scratch session, which is already open.

*What it returns.* `Timewalk(version, dump_version, replayed, skipped, fingerprint_version, differences)`, frozen:
`replayed` a tuple of `Replayed(entry, source)`, `skipped` a tuple of `Skipped(entry, reason)`, `entry` the
`LedgerEntry`, both in version order; `fingerprint_version` and `differences` come from the comparison below.

*The comparison.* The same read-only REPEATABLE READ transaction of the source also reads the fingerprint recorded at
exactly `version` (only the last row of a run records one, so an intermediate row of a multi-step run has none). When
there is one, then, after the replay, the scratch database is read over the schemas that fingerprint covers, in a
read-only REPEATABLE READ transaction under the settings `infinite.fingerprint` pins, and compared exactly as
`infinite.drift` compares a live database (the same comparison, restricted to the kinds the recorded document holds):
`Timewalk.fingerprint_version` is `version` and `Timewalk.differences` a tuple of `Difference(kind, name, change)`
(`removed`: the recorded fingerprint holds it and the rebuild lacks it; `added`: the rebuild has it and the fingerprint
does not; `changed`). A recorded schema the rebuild lacks does not raise: its objects read as `removed`. When no
fingerprint is recorded at `version`, `fingerprint_version` is `None`, `differences` is empty and nothing was compared.
A difference means the dump and the archived steps do not rebuild the schema the fingerprint saw (a change made outside
Caverns' steps, an accepted row, a row skipped).

*Refusals.* Everything is decided, from the source's snapshot and read-only queries of the scratch database, before
anything is written to the scratch database, and every reason found goes into one `TimewalkRefused` (`.reasons`, a
tuple of strings, all in the message): no dump at or before `version` ("baseline with dump=, or record_dump"); a
`baseline` row that is not the last of its run (whatever dumps exist), refused alone with
`version V is inside a baseline run: only its last row (L) can be rebuilt`; a
`baseline` row after the dump without a dump of its own (the baseline of another changeset, taken later, needs
`record_dump`); an `applied` row with neither archived SQL nor a supplied step of its checksum (naming its version,
changeset and label); a scratch database that is the source (the same `current_database()` and
`pg_postmaster_start_time()`); a scratch database that is not empty (the kinds checked, and no others: a schema other than `public`, `pg_catalog`,
`information_schema`, `pg_toast` and temporary schemas; in `public` a relation, routine, standalone type, collation,
operator, operator class or family, text search configuration, dictionary, parser or template, or conversion; an
extension other than `plpgsql`, a foreign data wrapper, a foreign server, a publication, an event trigger, a cast
a user created, a procedural language no extension owns, an access method a user created, a transform or a default
privilege; the reason names what was found, with counts such as `1 collation` and `2 collations`). `VersionNotFound` (`.version`) when no ledger row has `version`;
`LedgerNotInstalled` unless every own step is applied (before `install()`, or on an install of an earlier release that
lacks `archive` or `schema_dump`: "call install()"), the one check every Timewalking function and `baseline` share.

*Failures.* A statement the database rejects raises `TimewalkFailed` from the driver's error (`.version` the row's ledger
version and `.label` its label; for the dump, D and `"schema dump"`; `.reason` is `SQLSTATE: message`, never the
statement). Only an error that carries a SQLSTATE other than a connection exception (class `08`) or an operator
intervention (class `57P`: a terminated backend, a restart), and after which the scratch connection is still open, is
wrapped: a lost connection, a terminated backend or an OS error propagates as it is (`chromie timewalk`: exit 2, not a
finding). A failed dump is rolled back. **The scratch database is left as the failure left it**: the steps before the
failed one stay committed (a failed step outside a transaction may leave its partial effect), so drop the scratch
database and create a new one to try again. Each replayed step is logged through the `caverns_of_time.timewalking`
logger at INFO. Step SQL and dumps run on the scratch database as stored (a leading byte-order mark apart); a step that
reads or writes outside the database (a `COPY ... PROGRAM`, a call to another database) runs there too. `chromie
timewalk` is the command.

`record_dump(connection, version, dump)` attaches a dump to a `baseline` row that has none (a baseline taken before
dumps existed, or without one): `dump` is a `pathlib.Path` (a `ChangesetError` for anything else) to a plain-format,
schema-only `pg_dump` file, read and scanned as `baseline(dump=)` does it (`BaselineRefused` for a file that cannot be
used) and stored, once and verbatim, in `caverns.schema_dump` in one transaction under the advisory lock, through the
same writer. `VersionNotFound` for a version no row has; `TimewalkRefused`, checked in this order, for a row that is
not a `baseline` row, a `baseline` row that is not the last of its run (the last row is the changeset's highest
`baseline` version in the ledger; the reason names it, `version V is not the last row of its baseline run: attach the
dump to version L`: the dump of a baseline sits at its last row, as `baseline(dump=)` stores it) and a version that has a dump already (it is never
replaced); `LedgerNotInstalled` unless every own step is applied; `CavernsError` on a standby or a read-only session.
Nothing is written when it refuses.

**Showing a step's SQL.** `show(connection, version, *, changesets=()) -> ArchivedStep` returns the ledger row at
`version` and the SQL of its step, for any outcome (`applied`, `failed`, `accepted`, `baseline`, Caverns' own).
`ArchivedStep(entry, sql, source)` is frozen: `entry` the `LedgerEntry`, `sql` the SQL exactly as stored (the step
archive's text; the marker line of a non-transactional step included), `source` `"archive"`
(`timewalking.SOURCE_ARCHIVE`) or `"changeset"` (`SOURCE_CHANGESET`). The SQL comes from the archive by the row's
checksum, else from the step with that checksum of a supplied changeset (`changesets`, a collection of `Changeset`
values) or of Caverns' own changeset, which is always supplied: the own steps before `archive` predate the archive, so
only the changeset shows them. A row with neither (recorded before the archive existed) has `sql` and `source` `None`:
the row is still returned. It reads the row and the archive in one read-only transaction and writes nothing. It refuses
as `timewalk` does: `ChangesetError` for a `version` that is not a positive integer or `changesets` that is not a
collection of `Changeset` values, `CavernsError` for a connection with autocommit on, `LedgerNotInstalled` unless every own step is applied, `VersionNotFound` for a version no
row has. `chromie show` is the command.

**Chromie, the command line.** `chromie` is installed with the `cli` extra
(`pip install 'caverns-of-time[cli]'`), which brings its driver, psycopg 3; the library itself imports
none. The connection string is required, from `--dsn`, else the `CAVERNS_DSN` environment variable: with neither
the command exits 2. libpq fills what the string omits from the standard `PG*` variables, as every libpq
client does, so name the host and database in the string. `chromie --version` prints `chromie <version>` and
exits 0 without connecting. Every command takes `--format text|json` (default `text`). Every JSON document is an
object whose first key is `"schema_version"` (`1`). Where a command's result is a list, it sits under `"rows"`
(`install`, `log`) or `"epochs"` (`epochs`, `delete-epoch`). An added key is not breaking; any other layout change
bumps `schema_version`. Results go to stdout, warnings and errors to stderr. Exit codes: 0 success, 1 a finding the
command exists to report, 2 a usage or environment error (bad arguments, no connection string, a refused connection, a
Caverns error); any other error, a driver or OS one included, is also exit 2, never a finding. When a connection fails
and the driver's message may quote a misread connection string, a fixed message replaces it: libpq cannot parse the
string or it holds a byte that is not UTF-8, an option other than `password` and `options` contains `=`, `@`, `;`, `&`
or `://` (in `user`, which may be an email address, `@` does not count, while `:`, `/`, `,`, `|` and a space do), a URI
has a raw `@` after a `/` or more than one, or a port is not a number up to 65535. Percent-encode special characters in
a URI's user name or password, and quote a value with spaces in the key=value form. Not every misreading is detected:
`postgresql://u:1234,s3cret/db`, a password that itself contains ` key=` or `&key=` and so lands in another option, or
one that lands in `dbname` or `host` without such a sign (a pgpass line, `h:1:db:u:PW`, given as the host), can still be
quoted. A legitimate user name that holds one of the signs listed for `user` (`svc/host@REALM`) gets the fixed message
too when the connection fails. An argument mistake (an unquoted value, an unknown flag) is reported in argparse's words,
except when they hold `://` or `password` followed by `=`, `:` or a space: a fixed message then replaces them, so pass
the connection string after the command as one quoted `--dsn` value, or in `CAVERNS_DSN`. The same signs in a directory
or `--dump` argument are a usage error before connecting when no such path exists. Only what a message would hold is
examined, so these are still printed: the rest of an unquoted password with a space (`--dsn password=my s3cret`), a
password under another spelling (`-W PW`, `pwd=PW`, a URI without `://`) and a connection string given as a name
(an epoch, changeset, step label, schema or table).
A reader that is gone, a closed stream and stdout's encoding never decide the outcome: a character the encoding lacks
(an icon, say) is written as a backslash escape unless you chose another error handler
(`PYTHONIOENCODING=ascii:replace`); the one exception is `show`, whose output is data. Once the reader of a pipe is
gone, or when the stream is closed, the command carries on silently and keeps its own exit code (a confirmation whose
question cannot be written is answered no). Output that cannot be written for another reason (a full disk) exits 2 when
it is stdout, and is dropped when it is stderr. That exit 2 does not mean nothing was done: the command's work may
already be committed (`apply` with a buffered stdout), so check `chromie log`. With stdout unbuffered
(`PYTHONUNBUFFERED`), `--help` and `--version` are not covered: they exit 0 on a full disk. Every command only reads
(`timewalk` writes the scratch database alone, `show` nothing) except `install`, which writes the ledger without asking,
`apply`, which writes the ledger and runs a changeset's SQL after asking, `baseline`, which writes the ledger and runs
nothing after asking, and `delete-epoch`, which deletes epochs' rows and asks first.

`chromie install` creates or updates the ledger by applying Caverns' own changeset (`nozdormu.install`): it writes
one ledger row per own step not yet applied, takes no argument beyond `--dsn` and `--format`, and asks nothing. It
prints the rows written as a `VERSION LABEL OUTCOME` table and `✅ Install complete — N own steps recorded.`; when the ledger
is already up to date it writes nothing and prints `ℹ️ Nothing to install — the ledger is up to date.`. `--format json`
prints `{"rows": [...]}` of the ledger rows written, each in the shape of `chromie log` (an empty list when nothing was written), and no status
lines. Exit 0 on success, installing or not; 2 when Caverns refuses (a read-only session or a standby, for one) or the
connection fails:

```text
VERSION  LABEL               OUTCOME
      1  ledger              applied
      2  fingerprint         applied
      3  epochs              applied
      4  privileges          applied
      5  fingerprint_server  applied
      6  acknowledgement     applied
      7  drift               applied
      8  archive             applied
      9  schema_dump         applied
✅ Install complete — 9 own steps recorded.
```

`chromie apply DIRECTORY` applies a changeset directory's pending steps (`nozdormu.apply`; the changeset is named after the
directory unless `--changeset NAME` says otherwise). It never installs the ledger: without one it exits 2 naming
`chromie install`. Flags: `--reapply LABEL`, `--accept LABEL` and `--acknowledge LABEL` (each repeatable, passed to
`apply`'s `reapply`, `accept` and `acknowledge`), `--on-drift refuse|warn` (default `refuse`), `--lock-timeout SECONDS`
(default 5; `0` keeps the session's own `lock_timeout`), `--dry-run` and `--yes`. In text mode it first prints the plan (in JSON only with `--dry-run`), the `status`
table with an `ACTION` column: `skip` (applied), `run` (pending), `reapply` or `accept` (named by the flag), `refused` (a
step the flags do not fit: an unnamed conflict, unknown or before-baseline step, or a named step of another status). The
plan is read without Caverns' lock, and `apply` reads the ledger again under it: if another runner applied steps
meanwhile, fewer rows are written than planned (none: the `Nothing to apply` line below). With a
`refused` step it skips the question and prints the library's refusal and hint (exit 2). When every step is applied it
still validates the flags' labels (exit 2 for a typo), then prints
`ℹ️ Nothing to apply — every step of changeset X is applied.` and exits 0. `--dry-run` prints the plan and
`ℹ️ Dry run — nothing applied.`, writes nothing and is advisory: the guard, the drift check and the refusal of
statements a step cannot run are skipped, so the real run may still refuse. Otherwise it asks `Apply N steps of
changeset X? [y/N]` (default no; unattended it needs `--yes`, else exit 2), then prints the rows written as a `VERSION
LABEL OUTCOME` table and `✅ Apply complete — N steps recorded for changeset X.`. A declined question prints `Aborted —
no changes were made.`, exit 0. Library warnings (acknowledged steps, accepted drift) go to stderr. A refusal prints the
library message and the flag that resolves it (`--acknowledge LABEL` for Murozond, `--reapply` or `--accept` for a
status refusal, `--on-drift warn` for drift; none for a statement a step cannot run) and exits 2. A failed step prints
`Step failed: LABEL (ledger version N)` and the database error (`SQLSTATE: message`) on the next line and exits 1; the
failure is recorded as a `failed` row. `--format json` prints `{"changeset", "written": [...]}`, the rows in the shape
of `chromie log` (`[]` when nothing was applied); with `--dry-run` it prints `{"changeset", "steps": [...]}`, the
`status` objects each with an `action`.

`chromie baseline DIRECTORY` records an existing database as the starting point of a changeset directory
(`nozdormu.baseline`; the changeset is named after the directory unless `--changeset NAME` says otherwise): one
`baseline` ledger row per step, nothing executed. Flags: `--through LABEL` (record the steps up to it; default every
step), `--schema NAME` (repeatable; the schemas watched, default every schema but `pg_*`, `information_schema` and
`caverns`), `--dump FILE` (a plain-format, schema-only `pg_dump` file, kept in the database for good; Timewalking
restores it), `--dry-run` and `--yes`. Without a ledger it exits 2 naming `chromie install`. `--dry-run` lists the steps that
would be recorded, the schemas watched and the dump file, then `ℹ️ Dry run — nothing recorded.`, and writes nothing;
a `--dump` the real run would refuse as unusable is refused the same way (exit 2). Otherwise
it asks `Record N steps of changeset X through step Y as already applied (schemas: ...)? A baseline cannot be undone. [y/N]`
(default no; unattended it needs `--yes`, else exit 2), then prints the rows written as a `VERSION LABEL OUTCOME` table and
`✅ Baseline complete — changeset X recorded through step Y (ledger versions A–B; schemas: ...).` (`ledger version A` for a
single row). A declined question prints `Aborted — no changes were made.`, exit 0. A refusal (the changeset already has
ledger rows, a missing schema, an unusable dump, an unknown `--through` step) exits 2. `--format json` prints
`{"changeset", "written": [...]}`, the rows in the shape of `chromie log`; with `--dry-run`
`{"changeset", "steps": [labels], "schemas": [...] or null, "dump": path or null}`.

`chromie log [--changeset NAME] [--limit N]` shows the ledger, newest first, as a table (`--limit` defaults to
20, `0` shows every row; `--format json` has `"rows"`, a list of objects with every ledger column, `recorded_at` as ISO 8601
with its offset, empty when there are none). An empty result is an information line, exit 0:

```text
VERSION  CHANGESET  LABEL     OUTCOME  RECORDED_AT (UTC)    BY
      2  app        1_schema  applied  2026-11-22 17:06:45  postgres
      1  caverns    ledger    applied  2026-11-22 17:06:45  postgres
```

`chromie status DIRECTORY [--changeset NAME]` loads the directory as a changeset (named after the directory unless
`--changeset` says otherwise) and prints each step's status with the version of the ledger row that decided it
(`-` when none) and its Murozond risk (`murozond.classify` of the step's SQL: `safe`, or the risk followed by its
findings' distinct reasons, e.g. `destructive (DROP TABLE)`). Exit 0 when every step is `applied`, 1 when any is not
(an error line lists them), 2 on a usage error such as a missing directory or a ledger that is not installed. `--format json` prints
`{"changeset": ..., "steps": [{"label", "status", "version", "risk", "findings": [{"risk", "statement",
"reason"}]}]}` (`findings` is `[]` for a safe step) with the same exit codes. After the summary line a warning
lists the steps that would need an acknowledgement to apply: not `applied`, not `unknown` (accepting runs no SQL)
and not safe. No warning otherwise:

```text
LABEL     STATUS   VERSION  RISK
1_schema  applied  2        safe
2_table   pending  -        destructive (DROP TABLE)
❌ 1 of 2 steps of changeset app not applied: 2_table (pending).
⚠️ 1 step needs an acknowledgement to apply: 2_table (destructive).
```

`chromie as-of EPOCH SCHEMA.TABLE [--limit N]` shows a table as it was at an epoch (`epochs.as_of`). `SCHEMA.TABLE`
is split at the first dot, both parts non-empty (`s.a.b` is schema `s`, table `a.b`). The text output is an
information line (the table, the epoch, its ledger version, when it was taken in UTC, the row count and the key)
and the rows as a table in the epoch's column order, `-` for a null, a boolean, number, list or object as compact
JSON; `--limit` defaults to 20 and `0` shows every row, and when fewer rows are shown than the epoch holds a last line
says so. `--format json` prints `{"epoch", "ledger_version", "taken_at" (ISO 8601 with its offset), "schema",
"table", "key", "columns": [{"name", "type"}], "row_count", "rows": [{column: value}]}`. Exit 0; 2 for an unknown
or a deleted epoch, a table the epoch lacks, a ledger that is not installed or a malformed `SCHEMA.TABLE`:

```text
ℹ️ public.users at epoch run-42 (ledger version 9, taken 2026-11-22 17:06:45 UTC): 2 rows, key (id).
id  email            nickname
1   ann@example.org  -
2   bob@example.org  bobby
```

```text
ℹ️ Showing 20 of 25 rows — --limit 0 shows all.
```

`chromie diff OLD NEW [--table SCHEMA.TABLE ...]` compares two epochs row by row (`epochs.diff`). `--table` (repeatable,
split at the first dot like `as-of`) narrows the comparison to those tables; a named table neither epoch holds is an
error. The text output is an information line naming both epochs and their ledger versions, then one line per
difference: `+` added, `-` removed, `~` changed, then its kind (`table`, `column` or `row`) and its name, table by table
(the table, its columns, then its rows added, removed and changed). A row is named by its table and its key as
compact JSON values, a changed row followed by the columns that differ, a column of another type by both types. A last
line counts the lines and the tables. Exit 0 when nothing differs, 1 when anything does, 2 on a usage or environment
error: an unknown or a deleted epoch, a table neither epoch holds, a table whose key (a name or a type) differs between the epochs,
a ledger that is not installed or a malformed `--table`. `--format json` prints `{"old": {"epoch",
"ledger_version"}, "new": {...}, "tables": [{"schema", "table", "change", "key": [...], "columns": [{"name",
"change", "old_type", "new_type"}], "added": [{key}], "removed": [{key}], "changed": [{"key", "old", "new"}]}]}`
with the same exit codes and no status lines:

```text
ℹ️ Comparing epoch run-41 (ledger version 9) with run-42 (ledger version 9).
~  column  public.codes.label: text → character varying(5)
~  row     public.codes (code="x"): label
-  column  public.users.tags
+  column  public.users.age
+  row     public.users (id=3)
-  row     public.users (id=1)
~  row     public.users (id=2): nickname
❌ 7 differences in 2 tables.
```

With nothing found: `✅ No differences between epochs run-41 and run-42.`

`chromie epochs [--limit N]` lists the epochs, newest first, deleted ones included (`epochs.catalog`): the epoch
number, name, ledger version, when it was taken in UTC and by whom, the number of tables and rows it holds (a deleted
epoch keeps these counts, its rows are gone) and when it was deleted (`-` when it was not). `--limit` defaults to 20
and `0` shows every epoch. `--format json` prints `"epochs"`, a list (empty when there are none), of `{"epoch", "name",
"ledger_version", "taken_at" (ISO 8601 with its offset), "taken_by", "caverns_version", "deleted_at" (ISO 8601 or
null), "tables": [{"schema", "table", "key", "columns": [{"name", "type"}], "row_count"}]}`. No epoch is an
information line. Exit 0; 2 for a ledger that is not installed:

```text
EPOCH  NAME    LEDGER  TAKEN_AT (UTC)       BY        TABLES  ROWS  DELETED (UTC)
    3  run-42       9  2026-11-22 17:06:45  postgres       2  1204  -
    2  run-41       9  2026-11-21 17:06:45  postgres       2  1190  2026-11-22 18:00:00
    1  run-40       7  2026-11-20 17:06:45  postgres       1    12  -
```

`chromie delete-epoch EPOCH [EPOCH ...] [--dry-run] [--yes]` deletes the named epochs and their rows (`epochs.delete`;
the catalog rows and the names stay). An epoch that is unknown or already deleted is a usage error and nothing is
deleted: the plan, for `--dry-run` and the confirmation alike, comes from `epochs.delete(..., dry_run=True)`, so the
error is the library's. Without `--yes` it asks on stderr, `Delete 2 epochs (run-42, run-40) and their 1216 rows?
[y/N]`, and only `y` or `yes` goes on: any other answer, the end of input or Ctrl-C prints `ℹ️ Aborted — no changes were
made.` and exits 0; when stdin is not a terminal (or is closed, `<&-`) it refuses without `--yes` (exit 2), so an
unattended run must pass `--yes`. `--dry-run` deletes nothing and asks nothing: it prints one line per epoch, newest
first, and `ℹ️ Dry run — nothing deleted.`. A deletion prints one `✅ Deleted epoch NAME (N rows in M tables).` line per
epoch, newest first. `--format json` prints `"epochs"`, the list of epochs in the shape of `chromie epochs` (those that
would be deleted with `--dry-run`, with `deleted_at` null; those deleted otherwise, with `deleted_at` set) and no status
lines. Exit 0; 2 for an unknown or an already deleted epoch, no confirmation possible, a ledger that is not installed:

```text
ℹ️ Would delete epoch run-40 (12 rows in 1 table, taken 2026-11-20 17:06:45 UTC).
ℹ️ Dry run — nothing deleted.
```

`chromie drift [DIRECTORY] [--changeset NAME] [--schema NAME ...]` compares the live schema with the last
recorded fingerprint (`infinite.drift`). `DIRECTORY` is optional: given, its changeset's applied steps whose
check is now false are reported too (`--changeset` names it as for `status`; without a `DIRECTORY` it is a usage
error). `--schema` (repeatable) narrows the report to those watched schemas. Each difference is a line, `+`
added, `-` removed, `~` changed, then its kind and name; a disagreement is `~  step`. Exit 0 when nothing differs,
1 on drift (an error line counts them), 2 on a usage error: no fingerprint recorded yet, a ledger that is not
installed, an unwatched schema, a missing directory. `--format json` prints
`{"fingerprint_version", "schemas", "differences": [{"kind", "name", "change"}], "disagreements":
[{"changeset", "label", "version"}]}` with the same exit codes and no status lines:

```text
ℹ️ Comparing with the fingerprint at ledger version 4 (schemas: public).
+  column  public.users.nickname
~  step    app/2_table: recorded applied, check now false
❌ Drift: 2 differences.
```

With nothing found: `✅ No drift — the live schema matches the fingerprint at ledger version 4.`

`chromie timewalk VERSION [--scratch-dsn DSN] [--changeset DIRECTORY ...]` rebuilds the schema as of ledger version
`VERSION` (a positive integer, else a usage error) in a scratch database and compares it with the fingerprint recorded
there (`timewalking.timewalk`). It opens two connections, the source (`--dsn` / `CAVERNS_DSN`, only read) and the
scratch database (`--scratch-dsn`, else the `CAVERNS_SCRATCH_DSN` environment variable; neither is a usage error), an
empty database you created; neither connection string is ever printed. `--changeset` is repeatable and, here only,
takes a **DIRECTORY** (named after the directory), not a name as in `log`, `status` and `drift`: its steps replay the
rows the archive lacks. A scratch connection that fails is reported as `cannot connect to the scratch database: ...`
(exit 2, never with the string). Text output: a heading, a table of the rows after the dump in version order
(`REPLAYED` is `archive`, `changeset`, `skipped (failed)`, `skipped (accepted)` or `skipped (caverns)`), a warning when
a failed or accepted row was left out, and the comparison, which prints as `drift` prints it (the compared-schemas
line, the differences, an error line that counts them):

```text
ℹ️ Timewalk to ledger version 7 from the schema dump of version 3.
VERSION  CHANGESET  LABEL   REPLAYED
      5  app        orders  archive
      6  app_old    legacy  skipped (accepted)
⚠️ 1 failed or accepted row left out: the rebuilt schema may differ from the recorded one.
ℹ️ Comparing with the fingerprint at ledger version 7.
-  column  public.orders.note
❌ Rebuild differs: 1 difference.
```

With nothing differing the last line is `✅ The rebuilt schema matches the fingerprint recorded at version 7.`; without a
fingerprint at `VERSION` the comparison is `ℹ️ No fingerprint recorded at version 7: the rebuilt schema was not
compared.`; without rows after the dump: `ℹ️ Nothing to replay — no ledger row after the schema dump of version 3.`
`--format json` prints `{"version", "dump_version", "replayed": [{"version", "changeset", "label", "source"}],
"skipped": [{"version", "changeset", "label", "reason"}], "fingerprint_version", "differences": [{"kind", "name",
"change"}]}`. Exit 0 when the schema was rebuilt and nothing differs, or nothing was compared; 1 on any difference, on
a skipped row whose reason is `failed` or `accepted` (a skipped Caverns row does not count: it never changes a
consumer's schema) and on a failed replay (`TimewalkFailed`); 2 on a usage or environment error (a lost connection
included), an unknown version or a refusal (`TimewalkRefused`: the error line lists every reason). A failed replay
prints, on stderr, `❌ Step failed: LABEL (ledger version N)` and the database error (`SQLSTATE: message`) on the next
line, then a warning that the scratch database is left as the failure left it; **with `--format json` nothing is printed
on stdout** (the exit code 1 and the stderr lines are the report).

`chromie show VERSION` prints the SQL archived for the ledger row at `VERSION` (a positive integer, else a usage
error), from the step archive or, for Caverns' own early steps, from the own changeset (`timewalking.show`; there is no
`--changeset`). Text output is the SQL **as stored, undecorated**: no icon, no heading, nothing else on stdout, with
one newline added when the SQL does not end in one (SQL that ends in a newline is printed unchanged), so a redirect
(`chromie show 7 > step.sql`) writes the step's SQL. **It is printed with no redaction**, as it is archived: step SQL
must not carry secrets. SQL that stdout's encoding cannot hold is not escaped: nothing is written and it exits 2
(set `PYTHONIOENCODING=utf-8`, or use `--format json`). `--format json` prints `{"version", "changeset", "label", "checksum", "outcome", "source",
"sql"}` (`source` `"archive"` or `"changeset"`). Exit 0 when the SQL is shown; 2 on a usage or environment error, an
unknown version, a refusal and a row with no SQL archived (recorded before the step archive existed; nothing on stdout,
also with `--format json`):

```text
❌ Version 3 (changeset app, step users) has no archived SQL — the row predates the step archive.
```

## Interfaces & contracts

- `caverns_of_time.__version__`: the version from `pyproject.toml`; `0+unknown` in a checkout that was
  never installed.
- Logging: library code logs through `logging` under the `caverns_of_time` logger, to which the package attaches a
  `logging.NullHandler`, so nothing is printed unless the application configures logging.
- `Step(label, sql, check=None)`: the label is a non-empty single line without surrounding whitespace;
  the SQL is not blank. A check is one statement returning exactly one row with one boolean column, true when the
  step's effect is already present. `Step.from_file(path, *, label=None, check=None)` reads UTF-8 text. A
  byte-order mark alone is no SQL and an empty check.
- `Step.transactional`: a read-only property, `False` when the SQL's first line is `-- caverns:no-transaction` (see
  the model); such a step holds exactly one statement, else `ChangesetError`.
- `Step.checksum`: the SHA-256 hex of the SQL as UTF-8 after line endings are normalised to `\n` and the
  whole text's leading and trailing ASCII whitespace (space, tab, LF, CR, FF, VT) is trimmed; any other
  character, a non-breaking space included, is kept. It covers the SQL only, not the label, the
  check or the changeset name, so a comment change inside the SQL changes it and a re-indent of the
  whole file does not.
- `Changeset(name, steps)`: the name follows the label rules; at least one step; labels are unique. The
  name `caverns` is Caverns' own.
- An invalid step, changeset or argument raises `ChangesetError`, naming the offending value; other refusals
  have their own errors, listed with each function below.
- The connection: any DB-API 2.0 connection with `%s` parameters. The `Connection` protocol names what is
  used (`cursor()`, `commit()`, `rollback()`, a readable `autocommit`; a cursor's `execute`, `fetchone`,
  `fetchall`, `close`), so psycopg 3 and psycopg2 connections both fit and the package imports no driver.
  Caverns commits and rolls back itself: pass a connection with **autocommit off**.
  Every public function first refuses, with a `CavernsError` that names the fix, a connection with
  autocommit on, and a connection whose open transaction has written something (checked with
  `pg_current_xact_id_if_assigned()`); the caller's work is not rolled back, so it can commit it and call
  again. A connection whose transaction has already failed, or that is lost, is refused the same way
  (a `CavernsError` from the driver's error), and also left untouched: roll it back or reconnect, then call again. A transaction that only read is accepted and ended with a
  rollback, which also ends anything transaction-scoped the caller set in it (`SET LOCAL`, an uncommitted
  `SET`, transaction-level locks). A psycopg 3 connection inside `with conn.transaction():` is unsupported,
  because Caverns must commit and roll back itself. A step's SQL and check run as written (a leading byte-order mark
  apart, see "Nozdormu, the model"), with no parameters, so a `%` in them is literal.
- Every write (`install`, `apply`, `baseline`, `record_dump`, `register`, `unregister`, `snapshot` and `delete` without `dry_run`)
  also refuses, with a `CavernsError` and before it writes anything, a database that is a standby
  (`pg_is_in_recovery()`: "the database is a standby (in recovery): Caverns writes only to a primary") and a
  session that cannot write (`transaction_read_only` is `on`, as when `default_transaction_read_only` is set:
  "the session is read-only (default_transaction_read_only is on): Caverns needs a session that can write"). The
  read-only functions (`preflight`, `history`, `drift`, `fingerprint`, `tracked`, `catalog`, `as_of`, `diff`
  and `delete` with `dry_run`) are not checked.
- `install(connection) -> list[LedgerEntry]`: the rows written, one per own step not yet applied, `[]` when
  Caverns is already installed; an `accepted` row for an own step whose table exists without its row. Raises
  `CavernsError` for a `caverns` schema or relation owned by a role whose privileges the current
  role does not inherit, for a ledger table without its firing triggers, or when the wait for Caverns' lock, held for
  the whole call, times out.
- The ledger, `caverns.ledger`, one row per recorded event:

  | Column | Holds |
  |---|---|
  | `version` | identity; the ledger version, the order of events |
  | `changeset`, `label` | the step the row is about |
  | `checksum` | the step's checksum (64 lower-case hex digits) |
  | `outcome` | `applied`, `failed`, `baseline` or `accepted` |
  | `fingerprint` | required on `baseline`, else null |
  | `error` | on `failed` only: the SQLSTATE and the primary message (`<SQLSTATE>: <message>`), never the DETAIL, HINT or CONTEXT; an error without a SQLSTATE keeps the first line of its text. Step SQL must not carry secrets: a primary message can quote a literal of the failing statement. |
  | `duration_ms` | how long the step ran, when it ran |
  | `recorded_at`, `recorded_by` | `clock_timestamp()` and `current_user` at insert |
  | `caverns_version` | the package version that wrote the row |

  An index on (`changeset`, `label`, `version`) serves the reads. The ledger is append-only: triggers
  reject UPDATE, DELETE and TRUNCATE (hard rule 5); a correction is a new row. `LedgerEntry` carries these
  columns in this order.
- `preflight(connection, changeset) -> list[StepStatus]` and `Status` (`applied`, `pending`, `unknown`,
  `conflict`, `before_baseline`). A check that is not one statement, does not return exactly one row with one boolean
  column, or raises a database error, is a `ChangesetError` naming the step; so is a `baseline` row at a step the changeset lacks.
  `LedgerNotInstalled` is raised when Caverns' own changeset is not fully applied (call `install` first,
  also after an upgrade that added an own step).
  `PreflightRefused` carries `statuses`; `StepFailed` carries `label` and `version`.
  The changeset name `caverns` is refused with a `ChangesetError`: the public functions take a consumer's
  changeset only.
- `history(connection, *, changeset=None, limit=None) -> list[LedgerEntry]`: the ledger rows, newest first
  (by version); only *changeset*'s when given (Caverns' own `caverns` included: reading is allowed), at most
  *limit* rows (`None`: all). It runs in one read-only transaction and writes nothing. Raises
  `LedgerNotInstalled` when the ledger table does not exist, and `ChangesetError` for an invalid changeset name or a
  *limit* that is not an integer from 1 to 9223372036854775807, the bigint maximum (a `bool` is not one).
  `chromie log --limit` takes 0 to the same maximum.
- `apply(connection, changeset, *, reapply=(), accept=(), acknowledge=(), on_drift="refuse", lock_timeout=5.0) -> list[LedgerEntry]`: the rows written, in order
  (`[]` when nothing is to do). A statement a step cannot run (a `ROLLBACK`, a client `COPY`; see apply), a bare string for `reapply`, `accept` or `acknowledge`, a label in both `reapply` and `accept`, an `on_drift` that is not `"refuse"` or `"warn"`, an `acknowledge` label the changeset lacks or whose step does not run or is safe (see the guard), or a `lock_timeout` that is not
  `None` or a number from 0.001 to 2147483.647 (a `bool` is not one) is a `ChangesetError`. The run holds Caverns' session lock throughout; a wait for it that times out is a `CavernsError`, nothing written, and so is a failed release after a completed run (its rows stand).
  Raises `PreflightRefused` (attribute `statuses`, the offending steps), its subclass `GuardRefused` (attributes `statuses` and `classifications`, parallel tuples: a step that is not safe and not named in `acknowledge`), `DriftRefused` (attributes `fingerprint_version` and `differences`: the live schema differs from the latest fingerprint and `on_drift` is `"refuse"`), `StepFailed` (attributes `label`
  and `version`, the failed row's ledger version; its `__cause__` is the driver's error), a plain
  `CavernsError` (its `__cause__` is the step's error) when a failed step cannot be recorded or a step outside a
  transaction ran and its row could not be written, the driver's own error when the connection is lost during a step
  (nothing recorded), and the errors of `preflight`. A run that writes rows stores a fingerprint and, with `on_drift="warn"`, logs drift warnings and records the drift (see apply).
- `baseline(connection, changeset, *, through=None, schemas=None, dump=None) -> LedgerEntry`: the `through` step's row (one
  row is written per step up to it). Raises
  `BaselineRefused` (the changeset has rows; a named schema that does not exist; a `dump` that is unusable, see the baseline dump) and `ChangesetError` (a
  `through` the changeset lacks, a bare string for `schemas`, an empty `schemas`, a `dump` that is not a `pathlib.Path`). It stores the fingerprint and, given `dump`, the dump.
- `infinite.fingerprint(connection, *, schemas=None) -> Fingerprint`: `Fingerprint(schemas, document, hash, server_version)`, a
  frozen dataclass of the sorted, unique schema names (a tuple), the document, its SHA-256 hex and the server's
  `server_version_num` read in the same transaction (`int | None`: None only for a row recorded before the
  `fingerprint_server` step; the hash covers the document alone); without
  `schemas`, the watched ones. It runs in one read-only REPEATABLE READ transaction and writes nothing. Raises
  `ChangesetError` for a bare string, a name that is not a string or an empty collection for `schemas`, and for a named
  schema that does not exist; the connection is checked as for every public function.
- `infinite.drift(connection, changeset=None, *, schemas=None) -> Drift`: `Drift(fingerprint_version, schemas,
  differences, disagreements)`, a frozen dataclass of the ledger version of the fingerprint compared with, the
  schemas compared (a tuple), the `Difference(kind, name, change)` values (`kind` one of the ten kinds, `change`
  `added`, `removed` or `changed`) and the `StepStatus` values of the disagreements, each a tuple. Read-only
  transactions, nothing written. Raises `LedgerNotInstalled` before
  `install()` (the fingerprint table does not exist or lacks its `server_version` column; given a *changeset*, also before the `epochs` step, by its
  `preflight`), `NoFingerprint` when none is recorded, `ChangesetError`
  for a bad `schemas` or one that is not watched, and the errors of `preflight` for a `changeset`.
- `epochs.register(connection, schema, table, *, key=None) -> TrackedTable`: opts the table in and returns its
  registry row as stored. *schema* and *table* are non-empty strings, exact names; *key* is None (the primary key) or a
  non-empty sequence of distinct column names, never a bare string. Raises `ChangesetError` for a bad argument,
  `LedgerNotInstalled` when the epoch tables do not exist (call `install()`, also after an upgrade) and
  `EpochRefused` for a table that is missing or not a table, a key column it lacks, or no `key` without a primary key.
  The arguments are checked before the database is asked.
- `epochs.unregister(connection, schema, table)`: removes the registry row, past epochs untouched. Raises
  `ChangesetError`, `LedgerNotInstalled` and `EpochRefused` (the table is not registered).
- `epochs.tracked(connection) -> list[TrackedTable]`: the registry ordered by schema and table, in one read-only
  transaction that writes nothing. Raises `LedgerNotInstalled`.
- `epochs.snapshot(connection, name, *, lock_timeout=5.0, max_bytes=1073741824) -> Epoch`: copies every registered table into a new epoch called *name* (a
  label-style name, unique for good). Raises `ChangesetError` for a bad name, `lock_timeout` or `max_bytes`, `CavernsError` when Caverns' lock times out, `LedgerNotInstalled` and `EpochRefused`
  (no registered table, a name taken, a registered table or key column that is gone, a table with row-level security
  the role does not bypass, a size above `max_bytes`, a key too large for an index entry, a value that cannot be read
  as jsonb, a key with duplicates or nulls); a refusal writes nothing. The role needs table-level `SELECT` on each
  registered table: a role with column-level grants only is refused (`42501`, the driver's error). Logs `snapshot NAME:
  about N bytes in M tables`, then `took epoch NAME at ledger version V: N rows in M tables`.
- `epochs.catalog(connection, *, limit=None) -> list[Epoch]`: the epochs newest first, deleted ones included, at
  most *limit* (None: all) in one read-only transaction that writes nothing. Raises `ChangesetError` for a *limit*
  that is not a positive integer up to 9223372036854775807 and `LedgerNotInstalled`.
- `epochs.delete(connection, names, *, dry_run=False) -> list[Epoch]`: deletes the epochs called *names* (a non-empty collection of valid
  names, never a bare string; duplicates collapse): a tombstone, then the epoch's `epoch_row` rows. The catalog and
  source rows stay and the name stays taken. One transaction under the advisory lock, every name resolved before
  anything is written: all or nothing. Returns the deleted epochs re-read in one query (`deleted_at` set), newest
  first. With *dry_run* the same validation and errors run in a read-only transaction without the lock, and the epochs
  that would be deleted are returned (`deleted_at` None) with nothing written. Raises
  `ChangesetError` for a bad *names*, `LedgerNotInstalled`, `EpochNotFound` (an unknown epoch) and `EpochRefused` (an
  already deleted epoch). Logs `deleted epoch NAME: N rows in M tables` per epoch.
- `epochs.as_of(connection, epoch, schema, table, *, limit=None) -> TableAt`: the table as it was at the epoch named
  *epoch*, rows ordered by key, at most *limit* (None: all) in one read-only REPEATABLE READ transaction that writes
  nothing. Raises `ChangesetError` for a bad argument (a *limit* that is not a positive integer up to
  9223372036854775807 included), `LedgerNotInstalled`, `EpochNotFound` (no such epoch, or the epoch lacks the table)
  and `EpochRefused` (a deleted epoch).
- `epochs.diff(connection, old, new, *, tables=None) -> EpochDiff`: the difference between the epochs named *old* and
  *new* (the same name is allowed: no difference), in one read-only REPEATABLE READ transaction that writes nothing.
  *tables* is None (every table of either epoch) or a non-empty collection, never a bare string, of `(schema, table)`
  pairs of non-empty strings; duplicates collapse. Raises `ChangesetError` for a bad argument, `LedgerNotInstalled`,
  `EpochNotFound` (an unknown epoch, or a named table neither epoch has) and `EpochRefused` (a deleted epoch, or a table
  whose key, a column name or a key column's type, differs between the epochs).
- `EpochDiff(old, new, tables)`: a frozen dataclass of the two `Epoch` values and a tuple of the `TableDiff` values of
  the tables that differ, ordered by schema and table (empty: no difference). `TableDiff(schema, table, change, key,
  columns, added, removed, changed)`: `change` is `added` or `removed` (a table in one epoch only: `columns`, `added`,
  `removed` and `changed` empty) or `changed`; `key` the key columns; `columns` a tuple of `ColumnChange(name, change,
  old_type, new_type)` (`change` `added`, `removed` or `changed`; the type the column lacks is None); `added` and
  `removed` tuples of key dicts in declared key order; `changed` a tuple of `RowChange(key, old, new)`, the dicts of the
  columns that differ in column order, values as JSON holds them. All frozen.
- `TableAt(epoch, table, rows)`: a frozen dataclass of the `Epoch`, its `EpochTable` and a tuple of row dicts keyed
  by the epoch's column names in column order, values as JSON holds them.
- `Epoch(epoch, name, ledger_version, taken_at, taken_by, caverns_version, deleted_at, tables)`: a frozen dataclass;
  `deleted_at` is None until the epoch is deleted, `tables` a tuple of `EpochTable` ordered by schema and table.
  `EpochTable(schema, table, key, columns, row_count)`: `key` a tuple of column names, `columns` a tuple of
  `Column(name, type)` in column order. All frozen.
- `TrackedTable(schema, table, key, registered_at, registered_by)`: a frozen dataclass; `key` is a tuple of column names.
- `murozond.classify(sql) -> Classification`: `Classification(risk, findings)`, a frozen dataclass of the worst
  `Risk` (`safe`, `destructive`, `lock_hazard` or `unknown`, a `StrEnum` whose values are those strings) and a tuple
  of `Finding(risk, statement, reason)` values (`risk` never `safe`, `statement` 1-based, `reason` fixed keyword
  text), in statement order and then action order. It raises nothing for any text, runs no SQL and reads no database.
- The tables `caverns.acknowledgement` (one row per acknowledged step that ran) and `caverns.drift` (one row per run
  that proceeded past drift) are append-only own tables, created by the own steps `acknowledgement` and `drift`;
  their columns are documented above, and no function reads them in this release: query them.
- `timewalking.timewalk(source, scratch, version, *, changesets=()) -> Timewalk` and
  `timewalking.show(connection, version, *, changesets=()) -> ArchivedStep` and
  `timewalking.record_dump(connection, version, dump) -> None`: see Timewalking. `Timewalk(version, dump_version,
  replayed, skipped, fingerprint_version, differences)`, `Replayed(entry, source)` and `Skipped(entry, reason)` are
  frozen dataclasses, as is `ArchivedStep(entry, sql, source)`.
- The public names are `Connection`, `LedgerEntry`, `Status`, `StepStatus`, `Step`, `Changeset`, `Fingerprint`,
  `Difference`, `Drift`, `Classification`, `Finding`, `Risk`, `TrackedTable`, `Epoch`, `EpochTable`, `Column`, `TableAt`, `EpochDiff`, `TableDiff`, `ColumnChange`, `RowChange`, `Timewalk`, `Replayed`, `Skipped`, `ArchivedStep` and the functions above; the exceptions, all in `caverns_of_time.errors`, are
  `CavernsError` (the base), `ChangesetError`, `LedgerNotInstalled`, `PreflightRefused`, `GuardRefused`, `DriftRefused`, `StepFailed`,
  `BaselineRefused`, `NoFingerprint`, `EpochRefused`, `EpochNotFound`, `VersionNotFound`, `TimewalkRefused` and `TimewalkFailed`.
- The own changeset is never edited once released: a change to the ledger, the fingerprint table or the epoch
  tables is a new own step (hard rule 6). The DDL of each step is idempotent, and `caverns` is a reserved changeset name.
- No runtime dependency for the library; the CLI's driver (psycopg 3) is the optional `cli` extra. Adding
  a dependency is an ask-first decision.

## Known limitations

- Caverns writes only to a primary: a standby (in recovery) and a read-only session are refused.
- A transaction-mode pooler is unsupported: the advisory lock needs a session, so connect directly or through a
  session-mode pooler.
- `preflight`, `drift` and `chromie status` take no lock, so during another runner's run they can read it half done: a
  false `unknown` (a step outside a transaction, or a `to_regclass()` check), or its committed steps as drift.
- PostgreSQL 18 is the only version tested.
- A step that runs outside a transaction (`-- caverns:no-transaction`) cannot be rolled back, and a crash between its
  statement and its ledger row leaves the effect without a row: give it a check, so that preflight reads it as
  `unknown`.
- Steps and checks run under the session's `search_path`, not a pinned one: schema-qualify them.
- A snapshot copies in one REPEATABLE READ transaction, so a very large table needs a quiet period and a
  `max_bytes` to match; copying in batches is not supported yet.
- `as_of` and `diff` hold their whole result in client memory: every row of the table for `as_of` (bound it with
  `limit`), every differing row of every compared table for `diff` (narrow it with `tables`; one table's differences
  are not bounded). Neither streams.
- An epoch stores every number exactly, but `as_of` and `diff` read it back with Python's `json`: a number printed
  with a fraction becomes a `float`, about 17 significant digits (`12345678901234567890.1` reads back as
  `1.2345678901234567e+19`; beyond a float's range, as `inf`, which `--format json` prints as `Infinity` or
  `-Infinity`, not valid strict JSON), one without becomes an `int`. A whole number of more
  than 4,300 digits is over Python's integer string limit: `as_of`, and `diff` on a changed row, raise Python's
  `ValueError` (`sys.set_int_max_str_digits` raises the limit). `NaN` and the infinities come back as strings. For exact
  digits, read `caverns.epoch_row` in SQL.
- `diff` compares the stored JSON inside PostgreSQL, exactly, so two numbers that differ beyond a float's digits are
  reported as changed with an old and a new value that print the same. Numbers compare by value, so it does not see a
  `numeric`'s scale (`1.0` and `1.00`), which the stored JSON keeps. Nor does it see what the JSON does not keep: the
  sign of a float zero, an array's lower bounds, a `json` column's spacing, key order and repeated keys (the last one
  is kept), and an SQL null against a JSON `null`. Of a column it compares the name and the type: not its order,
  default or constraints. A renamed column shows as one removed and one added.
- `ALTER TABLE ... ATTACH PARTITION` and `ALTER TABLE ... INHERIT` do not wait for a snapshot (an attach to a parent
  with a `DEFAULT` partition does): a child added while it runs is not locked with the others, and whether the epoch
  holds its rows depends on when it was added.
- `ALTER SCHEMA ... RENAME` does not wait for a snapshot: if another schema with the same table names takes its place
  meanwhile, the epoch can hold the new tables' rows or none. Do not swap schemas during a snapshot.
- Murozond reads keywords, not a parse tree, and guards against mistakes, not SQL written to hide a statement from it:
  a construct it does not model is read by its leading keywords, and a `DO` block, a function body and dynamic SQL
  are never read. Other statements that change name resolution (for example a `GRANT` on a schema earlier in the
  `search_path`) do not end the created-table exemption. A `MERGE` in the `WITH` of a `CREATE TABLE ... AS` that
  deletes nothing but reads a column named `delete` right after a `CASE`'s `THEN` is rated `destructive`.
- A `COMMIT` in a step commits part of it apart from its ledger row, and on psycopg2 a plain one can also leave an
  `applied` row for a step that raised, or cause false drift: see "`COMMIT` in a step".
- Table rewrites and scans Murozond does not flag (each is rated `safe`):
  - a volatile `DEFAULT` on `ADD COLUMN`;
  - `ADD COLUMN ... GENERATED ... AS IDENTITY` and `serial` (a volatile fill);
  - `ADD COLUMN ... REFERENCES` with a default (a foreign-key check scan);
  - `ALTER COLUMN ... SET EXPRESSION AS` (PostgreSQL 17+);
  - `SET ACCESS METHOD`;
  - `ADD COLUMN ... CHECK (...)`: scans the table without rewriting it, under `ACCESS EXCLUSIVE`;
  - `ADD COLUMN` whose type is a domain with a constraint (`CHECK` or `NOT NULL`): rewrites the table, with or
    without a default, under `ACCESS EXCLUSIVE`;
  - `CREATE TABLE ... PARTITION OF` a table that has a default partition: scans the default partition under
    `ACCESS EXCLUSIVE`;
  - `ADD PRIMARY KEY USING INDEX` on nullable columns: sets them `NOT NULL`, so it scans the table under
    `ACCESS EXCLUSIVE` (no scan when they are already `NOT NULL`);
  - `ALTER TYPE ... ALTER ATTRIBUTE ... TYPE ... CASCADE`: rewrites every typed table of that type, under
    `ACCESS EXCLUSIVE`;
  - `ADD CONSTRAINT ... NOT VALID` with `VALIDATE CONSTRAINT` in the same step: the validation scans the table while
    the lock of the `ADD` is still held, `ACCESS EXCLUSIVE` for `CHECK` and `NOT NULL`, and `SHARE ROW EXCLUSIVE` on
    both tables (writes wait) for a foreign key. Validate in a later step: it scans under `SHARE UPDATE EXCLUSIVE`
    (and `ROW SHARE` on the referenced table), which lets writes through;
  - `ADD COLUMN ... GENERATED ALWAYS AS (...) VIRTUAL NOT NULL` (`VIRTUAL` is the default): scans the table without
    rewriting it, under `ACCESS EXCLUSIVE`. Add the column without `NOT NULL`, then `ADD CONSTRAINT ... NOT NULL
    <column> NOT VALID`, and validate that in a later step;
  - `ALTER CONSTRAINT ... ENFORCED` on a foreign key: checks every row, reading both tables, under
    `ACCESS EXCLUSIVE` on the referencing table and `SHARE ROW EXCLUSIVE` on both. The constraint cannot be altered to
    `NOT VALID`: instead add a second foreign key `NOT VALID`, validate it in a later step, then drop the unenforced
    one (`destructive`, so acknowledged);
  - a foreign key added to a table created and filled in the same step: the check reads the new and the referenced
    table, and writes to the referenced table wait from the `ADD` until the step commits (`SHARE ROW EXCLUSIVE`).
    Create and fill the table in one step, add the key `NOT VALID` in the next and validate it in a third.
- The drift check runs in its own transaction before the first step: drift made between it and the first step is not
  seen, and the run's fingerprint absorbs it unrecorded.
- Murozond reads strings as with `standard_conforming_strings = on` (PostgreSQL's default); `apply` does not check the
  setting, and with it off a backslash in a plain string can hide a statement from the classifier, and from the count
  of a check's statements and the refusal of those a step cannot run. A `SET
  standard_conforming_strings = off` in one step also makes a later step's plain strings read differently from how
  Murozond reads them. Not tightened yet.
- `ALTER DOMAIN ... ADD CONSTRAINT` without `NOT VALID` and `ALTER DOMAIN ... SET NOT NULL` scan every column of the
  domain but are not flagged. Not tightened yet.
- A run stopped after its first row but before its last (killed, connection lost) leaves the latest fingerprint older than
  the ledger; the next `apply` then reads the run's own effect as drift and refuses by default: check `chromie
  drift`, then apply once with `on_drift="warn"`.
- A timewalk rebuilds only what the dump and the archived steps describe: a row recorded before the step archive
  existed needs its changeset supplied, a `baseline` row after the dump needs `record_dump`, and an `accepted` row is
  not replayed (a database changed outside Caverns' steps rebuilds without that change). A failed timewalk leaves its
  scratch database as it is: drop it and create another.
- A rebuild and the schema `public`, which a new scratch database already has: the recommended dump never says whether
  `public` exists (it writes no `CREATE SCHEMA public`, and nothing for it when the source has no `public`), but
  `pg_dump --schema=public` writes `CREATE SCHEMA public;`, and so may a step after the baseline (on a source that had
  no `public` at the baseline). Either fails there with `TimewalkFailed` (`42P06`). For such a rebuild, run
  `DROP SCHEMA public` in the scratch database before the timewalk: an absent `public` passes the emptiness check.
- Logical replication of the `caverns` schema is unsupported: the ledger, fingerprint and epoch tables are not
  designed to be replicated, and a subscriber's copy is not a ledger Caverns can write.

## Extending

Follow the adding-a-component workflow of the development skill
(`.claude/skills/caverns-of-time-development/references/workflows/adding-a-component.md`).

## See also

`ROADMAP.md` · `.claude/skills/caverns-of-time-development/references/architecture.md`
