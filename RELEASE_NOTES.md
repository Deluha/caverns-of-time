# Release Notes

What shipped, newest first. What is planned: `ROADMAP.md`.

## v0.2.0 — 2026-12-30

Corrections that make v0.1.0 do what its documentation says: no new command or parameter, and no change to the ledger
schema, checksum, fingerprint format or epoch layout. It is a minor release because it refuses some things v0.1.0
accepted, marked **Upgrade**. To upgrade, replace the package on every runner together; `install()` has no new own step
to apply. A pin such as `~=0.1.0` or `<0.2` must be raised by hand.

No deprecation warning was given: v0.1.0 did not announce these refusals, although `README.md`, "Stability", promises a
warning for at least one minor release first. This release is an exception to that rule; read the table below before
upgrading.

### Upgrade — what is refused now, and what to do

An index, most likely first; the detail is in the phase notes below.

| Refused now (v0.1.0 accepted it) | What to do | Phase |
|---|---|---|
| A step to run that Murozond now rates risky: destructive, lock hazard or unknown (`ADD COLUMN ... ARRAY[...] UNIQUE` too) | Name it: `--acknowledge LABEL`, or `acknowledge` in `apply` | 9, 10 |
| `acknowledge` naming a step now rated `safe` | Drop that label | 9, 10 |
| `reapply`, `accept` or `acknowledge` naming a step another runner applied meanwhile | Drop that label and run again | 10 |
| `snapshot` by a role with only column-level grants on a registered table (`42501`) | `GRANT SELECT ON <table>` | 11 |
| A step to run with its own `ROLLBACK` or `ABORT` | Rewrite the step | 10 |
| A check with several statements (accepted on psycopg2) | Rewrite it as one statement | 10 |
| `snapshot` above `max_bytes` once inheritance children are counted | Raise `max_bytes` | 11 |
| `baseline --dry-run` with a missing or unusable dump | Pass a usable `--dump` file | 12 |
| `baseline --dump` or `record_dump` with `COMMIT`, `END`, `ROLLBACK`, `ABORT` or `PREPARE TRANSACTION` | Remove the statement from the file | 12 |
| `install` on a ledger with a missing, disabled or replica-only trigger | Check the rows, restore the triggers | 10 |
| A baselined file holding only a byte-order mark, or several statements under a no-transaction line the mark hid | Add a comment, or delete that line (not just the mark); then `accept` | 10 |

Other changes: none refuses what worked in v0.1.0, but some can end a run with an error.

- Waits: a schema change needing `ACCESS EXCLUSIVE` on a registered table waits for a running snapshot, and a second
  runner or other write by Caverns waits for the whole run; its `lock_timeout` (5 s) can end that wait with an error.
- Exception types: code that caught the driver's error must catch `StepFailed` (a failure writing the ledger row or at
  commit) or `EpochRefused` (a value `snapshot` cannot store); `chromie apply` exits 1 for the former, not 2.
- `timewalk` resets session settings, user and role between runs: if a later run relied on an earlier run's `SET`, set
  that value on the scratch session first and commit it, or the rebuild differs or fails.
- A step with `COPY ... FROM STDIN` or `TO STDOUT`, which always failed, is now refused before anything runs.
- A run ends with `CavernsError`, its rows committed, when a transactional step calls `pg_advisory_unlock_all()`, or
  possibly behind a transaction-mode pooler (unsupported: connect directly or through a session-mode pooler). Remove
  the call before the step runs; once the step is recorded, leave its file as it is.
- A step already recorded with a `ROLLBACK` is not re-checked: compare the database with what it should have made.

### Phase 12 — CLI, Timewalking and release

- When a connection fails and `--dsn`, `--scratch-dsn`, `CAVERNS_DSN` or `CAVERNS_SCRATCH_DSN` looks malformed,
  `chromie` prints a fixed message instead of the driver's, which could quote the password. A `/`, `,`, `|` or space
  in the user name counts as malformed. Not every misreading is detected: see `caverns_of_time/README.md`.
- A mistake in the arguments (`chromie --dsn URI log`, the flag before the command) no longer prints most connection
  strings: a fixed message says to pass `--dsn` after the command, or to set `CAVERNS_DSN`. Not all are caught: see
  `caverns_of_time/README.md`. A directory or `--dump` argument that looks like one, and is no existing path, gets the
  fixed message too.
- With stdin closed (`<&-`), a command that would ask now refuses as any unattended run does (needs `--yes`, exit 2).
- A stdout encoding without the icons (a non-UTF-8 terminal or redirect) or a closed pipe (`chromie log | head -1`) no
  longer stops a command or turns its exit code into 2 or 120. `chromie show` still writes nothing and exits 2 when
  stdout cannot encode the SQL, and now says what to set. An error handler you chose (`PYTHONIOENCODING`) is kept.
- Output that cannot be written (a full disk) exits 2 when it is stdout; on stderr it is dropped and the command keeps
  its exit code. That exit 2 does not mean nothing was done: the work may already be committed, so check `chromie log`.
- `chromie baseline --dry-run` now loads the `--dump` file. **Upgrade:** a dry run with a missing or unusable dump,
  which exited 0, now exits 2 with the real run's message.
- `timewalk` no longer lets a session setting of one run (`SET search_path`, `SET ROLE`, ...) reach the next: after each
  row that has a fingerprint, the scratch session's settings, user and role are put back. Limits: the package README,
  "Timewalking". **Upgrade:** the replay assumes one session per run, as the CLI gives; where runs applied on one
  connection relied on an earlier run's `SET`, the rebuild now differs or fails: set the value on the scratch session
  and commit it before `timewalk`. A reset the database rejects is a `TimewalkFailed`. `temp_buffers` is not put back.
- A baseline dump with `COMMIT`, `END`, `ROLLBACK`, `ABORT` or `PREPARE TRANSACTION` is refused: what ran before it
  stayed on the scratch database when the restore failed. **Upgrade:** `baseline --dump` and `record_dump` now refuse
  such a file; remove the statement (a schema-only `pg_dump` writes none). A dump already stored is restored as before.
- A `\restrict` line inside a function body, another quote or a comment of a dump is no longer removed by the restore.
- The package README documents a limit of a rebuild: `CREATE SCHEMA public`, in a dump or a replayed step, fails on a
  scratch database that has `public`, as a new one does; drop `public` there first.

### Phase 11 — Epochs and drift reads

- `snapshot` now locks every registered table (`ACCESS SHARE`) before its first read, so a `TRUNCATE`, a table rename
  or a column drop committed by another session during a snapshot can no longer leave a table empty, mixed or failing in
  the epoch. **Upgrade:** a schema change on any registered table that needs `ACCESS EXCLUSIVE` (most `ALTER TABLE`
  forms, a table rename, `DROP TABLE`, `TRUNCATE`) now waits from the start of a snapshot to its end (and later
  queries on that table queue behind it), and a role needs table-level `SELECT` on each registered table: a role with
  column-level grants only, which v0.1.0 accepted, is now refused (`42501`).
- `as_of`, `diff`, the fingerprint, `drift` and `apply`'s drift check each read one consistent view (REPEATABLE READ),
  so a change committed by another session during the read no longer mixes two states (the package README,
  "Infinite, the fingerprint", states what catalog functions can still show).
- `snapshot`'s `max_bytes` estimate now counts inheritance children at any depth, whose rows the snapshot copies (not
  a partition pending detach or another session's temporary child, which it does not read).
  **Upgrade:** a snapshot of a parent with large inheritance children that passed in v0.1.0 may now be refused: raise
  `max_bytes`.
- A `json` value that `to_jsonb` cannot store (a `\u0000` escape, a lone surrogate, a number beyond `numeric`'s
  range), or a virtual generated column whose expression fails, now makes `snapshot` raise `EpochRefused` naming the
  table, column and SQLSTATE, not the driver's error; nothing is written, as before. **Upgrade:** code that caught the
  driver's error must catch `EpochRefused` (the error is its `__cause__`).
- The package README now documents how numbers read back from an epoch, what `diff` does not see, the memory `as_of`
  and `diff` take, what the fingerprint does not cover and a `TRUNCATE` or rewrite during `drift` or `preflight`.

### Phase 10 — Ledger and concurrency

- `install` now refuses, with nothing written, a `caverns.ledger` whose append-only triggers are missing, disabled or
  enabled for replicas only. **Upgrade:** check the ledger's rows, then restore the triggers with the statements in the
  package README ("The ledger's triggers").
- A step file, check file or schema dump with a byte-order mark now runs; the checksum and the stored text keep the
  mark, so recorded rows still match. A file holding only the mark is refused. **Upgrade:** Murozond now rates such a
  file's first statement for what it is, not `unknown`, so a step still to run may become `safe`, and `apply` refuses
  an `acknowledge` naming a safe step (`ChangesetError`): drop that label. A file baselined under v0.1.0 that holds only
  the mark, or whose mark hid the `-- caverns:no-transaction` line over several statements, now stops its changeset
  from being built: edit it and `accept` the step (package README, "Nozdormu, the model").
- Waiting for Caverns' lock no longer deadlocks with a `CREATE INDEX CONCURRENTLY` that the lock's holder runs in a
  step outside a transaction. The wait is now polled (about every 0.1 s) and holds no snapshot; it is not first come,
  first served, and `statement_timeout` no longer bounds it. **Upgrade:** a v0.1.0 runner still waits the old way and
  can still deadlock, so upgrade every runner.
- `apply` and `install` hold Caverns' lock for the whole run, so a second runner no longer reads a run in progress as
  drift or reports a false `unknown`, and `preflight` reads in one snapshot. **Upgrade:** a second runner, and every
  other write, now waits for the whole run, even with nothing to do, and may time out (`lock_timeout`, 5 s) where it
  used to interleave; `reapply`, `accept` or `acknowledge` naming a step applied meanwhile is refused. A transaction-mode
  pooler, already unsupported, can now fail a run at its end. A transactional step that calls
  `pg_advisory_unlock_all()`, which v0.1.0 reported as a success, now makes the run raise `CavernsError` at its end,
  with its rows committed.
- A comma inside `[ ]` no longer splits an `ALTER TABLE` action, so `ADD COLUMN ... DEFAULT ARRAY[x, y] UNIQUE` is
  rated `lock_hazard`, as documented. **Upgrade:** a step still to run with such an action, which v0.1.0 accepted, is
  refused until `apply` names its label in `acknowledge` (`chromie apply --acknowledge LABEL`).
- A step that fails while its ledger row is written (after `SET ROLE` to a role without rights on `caverns`, say) or at
  commit (a deferred constraint) now leaves a `failed` row and raises `StepFailed`, not the driver's error, and a lost
  connection raises the driver's own error, no longer one from the clean-up after it (lost after the statement of a
  step outside a transaction: a `CavernsError` saying its effect stands without a row). A step outside a transaction
  that leaves one open (`BEGIN`) no longer leaves the connection in it or with autocommit on. **Upgrade:** code that
  caught the driver's error for such a step must catch `StepFailed` (the error is its `__cause__`), and `chromie apply`
  now exits 1 for it, not 2.
- `apply` now refuses, before anything is written, a step to be run that holds a `ROLLBACK` or `ABORT` of its own
  transaction (`ROLLBACK TO SAVEPOINT` stays allowed) or a `COPY ... FROM STDIN` or `TO STDOUT`, and a check with
  several statements is refused on every driver, before it runs. **Upgrade:** v0.1.0 recorded such a `ROLLBACK` step
  as `applied` although what it did before the `ROLLBACK`, in that transaction, was undone (a step where nothing was
  undone is refused too), and psycopg2 accepted a several-statement check. A step already recorded is not checked, so
  compare the database with what such a step should have made; a step still to run, and any such check, must be
  rewritten.
- The package README now documents three kinds of limit: a `COMMIT` inside a step (accepted, not recommended), a check
  that names what an earlier pending step creates, and four more scans rated `safe`.

### Phase 9 — Guard and SQL reading

Murozond now flags statements it missed or rated `safe`, although the documentation calls them risky.

- A column label `case` in a `BEGIN ATOMIC` body no longer hides the statements after it (a following `DROP TABLE` was
  not seen), and a label `end` no longer ends the body early.
- `CREATE TABLE ... AS WITH ... (DELETE ...)`, the same with a `MERGE` that has a `DELETE` action, and
  `ALTER TABLE ONLY (name) DROP COLUMN` are rated `destructive`. The parenthesised `ONLY (name)` form is now read for
  every `ALTER TABLE` action, so its lock hazards are reported as documented.
- **Upgrade:** a step to be run (pending or reapplied) with one of these forms that v0.1.0 accepted is now refused
  until its label is named in `apply`'s `acknowledge` argument or with `chromie apply --acknowledge LABEL`. Steps
  already applied are unaffected. In the opposite direction, a pending step v0.1.0 flagged only through these
  misreadings (an `end` label in a `BEGIN ATOMIC` body, or `ALTER TABLE ONLY (name)` on a table created in the same
  step) can now be `safe`; `acknowledge` refuses a safe step, so drop its label from `acknowledge`.
- Property-based tests of the splitter, the classifier and the checksum. Hypothesis joins the `dev` extra only; no
  runtime dependency is added.
- The known limitations list further scans and rewrites that are rated `safe`.

## v0.1.0 — 2026-12-09

A generic Python library and CLI that gives a PostgreSQL database a recorded past: a migration ledger, a CLI, epochs,
drift detection, a destructive-change guard and scratch rebuilds (timewalking). Tested on PostgreSQL 18; Python
3.11–3.15.

### Phase 8 — First consumer adoption and release

The first release: an adoption guide, a stable JSON output, a stated stability policy, and the packaging, CI and
release workflow to publish it.

- `ADOPTING.md` guides a consuming project: install, the adapter in the consumer's repository, baselining an existing
  database, privileges, schema-qualified steps, a session-mode pooler and the DSN kept in the environment. An
  end-to-end adoption test follows the guide.
- JSON output is always an object carrying `"schema_version": 1`: `log` and `install` emit `{"rows": [...]}`,
  `epochs` and `delete-epoch` emit `{"epochs": [...]}`. **Upgrade:** a consumer reading the JSON of those four
  commands reads the new key.
- The README states the stability and deprecation policy (public surface, breaking changes only in a minor release
  with an Upgrade note, a deprecation warns for one minor release first) and the supported versions.
- Packaging: MIT licence metadata, classifiers, project URLs and the `py.typed` marker; the `caverns_of_time` logger
  has a `NullHandler`.
- CI runs on Python 3.11–3.15, checks the built distribution, holds a 95% coverage floor and runs `ruff format
  --check`, file-hygiene hooks and a dependency review; Dependabot waits 7 days before proposing a new release.
- The release workflow publishes on a `v*` tag that equals `v` plus the version, through trusted publishing to
  TestPyPI, then PyPI, and attaches the distribution to a GitHub Release.
- A code of conduct and an issue template.

### Phase 7 — Chromie write commands

Chromie writes: the ledger can be installed, a changeset applied and an existing database baselined from the command
line. Exit codes: 0 done, nothing to do, a dry run or a declined confirmation; 1 a failed step; 2 usage, environment
or any refusal.

- `chromie install` applies Caverns' own changeset and prints the rows written (`Nothing to install` when up to date).
- `chromie apply DIRECTORY` prints the plan (the `status` table with an ACTION column: `run`, `reapply`, `accept`,
  `skip`, `refused`), asks before writing (`--yes` unattended) and applies through `nozdormu.apply`. Flags:
  `--changeset`, `--reapply`, `--accept`, `--acknowledge` (repeatable), `--on-drift refuse|warn`, `--lock-timeout
  SECONDS` (default 5; 0 keeps the session's own), `--dry-run` (the plan only, advisory: the guard and the drift
  check run only on a real apply). A refusal names the flag that resolves it; a failed step prints its database
  error. No implicit install.
- `chromie baseline DIRECTORY` records an existing database as a changeset's starting point after a confirmation that
  lists the steps and the schemas watched. Flags: `--changeset`, `--through`, `--schema` (repeatable), `--dump FILE`,
  `--dry-run`, `--yes`.
- `chromie --version` prints the version without connecting.

### Phase 6 — Timewalking

A recorded past that can be rebuilt: every step's SQL and the baseline's schema dump are kept, and a scratch
database is brought to any ledger version. **Upgrade:** run `install()` once, as the schema's owner (own steps
`archive` and `schema_dump`), and grant runner roles `SELECT, INSERT` on `caverns.step_archive` and
`caverns.schema_dump`.

- `caverns.step_archive` (own step `archive`, append-only) keeps the SQL of each step a ledger row records, keyed by its
  checksum, for `apply`, `accept`, a failed step and `baseline`; the check SQL is not kept and earlier rows are not
  backfilled.
- `baseline(..., dump=None)` takes a `pathlib.Path` to a plain-format, schema-only `pg_dump` file and stores it
  verbatim in `caverns.schema_dump` (own step `schema_dump`, append-only), at the baseline's last row. Refused
  (`BaselineRefused`) before anything is written: an unreadable, custom-format or non-UTF-8 file, data (`COPY`,
  `INSERT`), `CREATE SUBSCRIPTION`, a user mapping, a `caverns` schema, a role switch (`SET ROLE`,
  `SET SESSION AUTHORIZATION`, the generic `SET session_authorization` and a quoted `"role"`, `RESET` of any; `pg_dump --use-set-session-authorization` is not supported) or a
  psql command other than the `\restrict` and `\unrestrict` lines of `pg_dump` 18. Recommended: `pg_dump --schema-only --no-owner --no-privileges
  --no-subscriptions --exclude-schema=caverns --format=plain`. A dump is kept for good and is not redacted: it must
  not carry secrets.
- `timewalking.timewalk(source, scratch, version, *, changesets=())` rebuilds the schema as it was at a ledger version in
  a scratch database the consumer creates: it restores the latest dump at or before the version, then replays each
  `applied` row after it from the step archive (else from a supplied changeset of the same checksum), one transaction
  per step. `failed`, `accepted` and Caverns' own rows are skipped and listed. The source is only read (one read-only
  REPEATABLE READ transaction). Refused with every reason in one `TimewalkRefused`, before the scratch database is
  touched: no dump, a `baseline` row after the dump without its own, a row with no SQL, a scratch database that is the
  source or not empty. A step whose SQL the database rejects raises `TimewalkFailed` and leaves the scratch database as
  it is; any other error (a lost connection, a terminated backend) propagates. `LedgerNotInstalled` until every own step is applied, for
  `baseline(dump=)` too.
  `timewalking.record_dump(connection, version, path)` attaches a dump, once, to the last row of a `baseline` run taken
  without one (an earlier row of the run is refused, naming the last row).
  New exceptions `VersionNotFound`, `TimewalkRefused` and `TimewalkFailed`.
- A timewalk compares the rebuilt schema, as `drift` compares, with the fingerprint recorded at exactly the version
  (`Timewalk.fingerprint_version`, `Timewalk.differences`; none recorded there compares nothing). `chromie timewalk
  VERSION [--scratch-dsn DSN] [--changeset DIRECTORY ...]` (`CAVERNS_SCRATCH_DSN` when no `--scratch-dsn`; here
  `--changeset` takes a directory, not a name) prints the rows replayed and skipped and the comparison; exit 0 for a
  rebuild with no difference, or nothing compared, 1 for a difference, a skipped `failed` or `accepted` row or a
  failed replay, 2 for usage, environment or a refusal.
- `timewalking.show(connection, version, *, changesets=())` returns an `ArchivedStep(entry, sql, source)`: the ledger row
  at the version and the SQL of its step, from the step archive, else from a supplied changeset or Caverns' own
  changeset (its early steps predate the archive); `sql` and `source` are `None` for a row from before the archive.
  Read-only. `chromie show VERSION` prints the SQL as stored (no redaction), undecorated; `--format json` prints
  `version`, `changeset`, `label`, `checksum`, `outcome`, `source` and `sql`; exit 0 shown, 2 for an unknown version, a
  refusal or a row with no archived SQL. The remaining `chromie` commands follow.

### Phase 5 — Murozond

The destructive-change guard, and what a run does about drift:

- `murozond.classify(sql)` returns a `Classification`: the worst `Risk` (`destructive`, `lock_hazard`, `unknown` or
  `safe`) and a `Finding(risk, statement, reason)` per risky statement or `ALTER TABLE` action. Rules in brief:
  every `DROP`, `TRUNCATE`, `DELETE` and `ALTER TABLE ... DROP` is destructive; `CREATE INDEX` without
  `CONCURRENTLY`, `ADD CONSTRAINT` without `NOT VALID`, `ALTER COLUMN TYPE` and `SET NOT NULL` are lock hazards;
  a `COPY` of a `DELETE` or `MERGE` query is destructive and `COPY ... PROGRAM` is unknown; `DO`, `CALL`, `SELECT`
  and any statement it does not know are unknown. There is no SQL parser: a lexer reads keywords, and a finding's reason is fixed text, never quoted SQL.
- The guard on `apply`: `apply(..., acknowledge=())` refuses with `GuardRefused` (a `PreflightRefused`) every step that
  would run and is not safe unless its label is named. The refusals come in order, all before anything is written:
  status, an invalid `acknowledge`, the guard, drift. Caverns' own changeset is exempt; `preflight` is unchanged.
- `caverns.acknowledgement` (own step `acknowledgement`, append-only) records each acknowledged step that ran, with its
  risk and findings, never its SQL.
- `chromie status` gains a `RISK` column (`destructive (DROP TABLE)`), a warning listing the steps that would need an
  acknowledgement, and `risk` and `findings` keys in its JSON. Exit codes are unchanged.
- Non-transactional steps: a step whose SQL starts with `-- caverns:no-transaction` (`Step.transactional` is
  `False`) runs outside a transaction, for `CREATE INDEX CONCURRENTLY` and the like. It holds exactly one statement and
  takes Caverns' lock for the session, so it needs a direct or session-mode connection. A failure leaves its partial
  effect, and Caverns logs a warning naming the invalid indexes it may have left.
- The fingerprint reads four more kinds: triggers, row-level-security flags, policies and enum labels. A fingerprint
  recorded earlier is compared only on the kinds it holds, so it reports no drift for the new ones.
- `apply(..., on_drift="refuse")`: a difference between the live schema and the last fingerprint now refuses the run
  with `DriftRefused`, nothing written (a behaviour change: `apply` used to only warn). `on_drift="warn"` logs it,
  records it in the new append-only `caverns.drift` (own step `drift`) and proceeds.
- **Upgrade:** run `install()` once, as the schema's owner: it adds the own steps `acknowledgement` and `drift`; until
  then `preflight`, `apply` and `baseline` raise `LedgerNotInstalled`. Grant `SELECT, INSERT` on
  `caverns.acknowledgement` and `caverns.drift` to runner roles; a runner without the `caverns.drift` grant cannot
  record a failure in a warn run. A run that used to pass with logged drift now refuses until it is run once with
  `on_drift="warn"`. Step SQL using `SELECT` or `CREATE INDEX` without `CONCURRENTLY` now needs `acknowledge`, and so
  does any other step that is not safe.

### Phase 4 — Hardening

What a second review found in Phases 1–3, fixed before new components:

- A step added at or before the baseline's step has its own status, `before_baseline` (`Status.BEFORE_BASELINE`);
  `apply` refuses the run until `reapply` or `accept` acknowledges it, and `chromie status` shows it and exits 1.
  `baseline` now writes one `baseline` row per step up to `through`, each with its step's checksum.
- A `failed` row's `error` is the SQLSTATE and the primary message (`<SQLSTATE>: <message>`), no longer the whole
  error: step SQL must not carry secrets.
- `apply(..., lock_timeout=5.0)` and `epochs.snapshot(..., lock_timeout=5.0)`: a wait for a lock gives up after
  5 seconds; the run bounds its wait for Caverns' lock until it has written a row (a timeout is a `CavernsError`,
  nothing written), then its later waits for it have no timeout, so a run is never stopped between its rows and its
  fingerprint. The failure record's wait is never bounded, even before any row; every step's own lock waits are
  bounded. With `None`, every wait is left to the session's own `lock_timeout`.
- Privileges: `install` refuses a `caverns` schema or relation owned by a role whose privileges the current role does not
  inherit, and the new own step `privileges` revokes every privilege of `PUBLIC` on the schema, its tables, sequences and
  functions. The grants a runner role needs are documented; the append-only triggers guard against mistakes, not
  against the schema's owner or a superuser.
- Every write is refused with a `CavernsError` on a standby and in a read-only session. A failed release of the
  snapshot's session lock, or one that finds the lock not held (a transaction-mode pooler), raises a `CavernsError`
  (the epoch stands) instead of a warning.
- The fingerprint is read under pinned output and definition settings and records the server's version: the own
  step `fingerprint_server` adds `caverns.fingerprint.server_version` and `Fingerprint.server_version`. A hash
  recorded under default settings is unchanged.
- `epochs.snapshot` refuses, before copying a row, a table with row-level security the role does not bypass (a
  superuser, `BYPASSRLS`, or the owner without `FORCE`), estimates the registered tables' size, logs it and refuses
  above `max_bytes` (default 1 GiB, `None` for no limit), and refuses a key too large for an index entry (measured
  uncompressed, so a long but compressible key is refused too); the README states the cost of its long REPEATABLE
  READ transaction.
- Steps and checks run under the caller's `search_path`, which is not pinned: schema-qualify them.
- Known limitations: Caverns writes only to a primary, logical replication of the `caverns` schema is unsupported,
  and the snapshot's session lock needs a direct or session-mode connection.
- **Upgrade:** a database installed by Phase 3 code must run `install()` again, which adds the `privileges` and
  `fingerprint_server` steps; until then `preflight`, `apply` and `baseline` raise `LedgerNotInstalled`, and so does
  `drift`. A changeset baselined by earlier code has a single baseline row, so its earlier steps now read
  `before_baseline`: acknowledge them with `accept`. `apply` and `snapshot` now give up after 5 seconds waiting for a
  lock (pass `lock_timeout=None` for the old behaviour), and a snapshot above 1 GiB now needs `max_bytes`.

### Phase 3 — Epochs

Run-level snapshots of opted-in tables:

- `epochs.register` / `unregister` / `tracked`: the opt-in registry, keyed by the primary key or a declared key.
- `epochs.snapshot(connection, name)`: copies every registered table into one named epoch, tagged with the
  ledger version, in one consistent REPEATABLE READ snapshot taken under Caverns' advisory lock; a key with
  duplicates or nulls refuses the whole snapshot. Rows are stored as jsonb with the epoch's own column list,
  their values printed under pinned settings (`TimeZone` UTC, `IntervalStyle` `postgres`, `extra_float_digits` 1,
  `bytea_output` hex, `DateStyle` `ISO, MDY`, `lc_monetary` `C`), so an epoch does not depend on the session that took it.
- `epochs.catalog`, `epochs.as_of` (a table as an epoch recorded it) and `epochs.diff` (columns added,
  removed or retyped; rows added, removed or changed by the key, compared on the columns both epochs have).
- Retention: nothing is pruned automatically; `epochs.delete` writes a tombstone and removes an epoch's rows,
  keeping its catalog row and its name. `epochs.delete(..., dry_run=True)` returns what would be deleted.
- `chromie epochs`, `chromie as-of EPOCH SCHEMA.TABLE`, `chromie diff OLD NEW [--table ...]` (exit 1 on a
  difference) and `chromie delete-epoch EPOCH ... [--dry-run] [--yes]`, the first command that writes.
- Caverns' own changeset gains the step `epochs`: `caverns.epoch_table`, `epoch`, `epoch_source`, `epoch_row`
  and `epoch_deletion`, append-only by trigger except the registry and the rows of a deleted epoch.
- New errors `EpochNotFound` and `EpochRefused`.
- **Upgrade:** a database installed by Phase 2 code must run `install()` again, which adds the `epochs` step;
  until then `preflight`, `apply` and `baseline` raise `LedgerNotInstalled`, and so does `drift` given a changeset
  (its `preflight` runs first); `drift` without one checks only `caverns.fingerprint`.

### Phase 2 — Chromie and Infinite

The command line and the drift detector:

- `chromie`, installed with the `cli` extra (psycopg 3; the library still has no runtime dependency).
  The connection string is `--dsn`, else `CAVERNS_DSN`; `--format text|json`; exit codes 0 success,
  1 a finding, 2 a usage or environment error.
- `chromie log` (the ledger, newest first, `--changeset`, `--limit`), `chromie status DIRECTORY` (each
  step's status) and `chromie drift [DIRECTORY]` (live schema against the last fingerprint, `--schema`).
- `nozdormu.history`: the ledger rows, newest first, optionally of one changeset and limited.
- Infinite: `infinite.fingerprint` reads six object kinds (tables, columns, indexes, constraints, views,
  functions) from the catalogs; `infinite.drift` returns a `Drift` of `Difference` values and, given a
  changeset, applied steps whose check is now false; `NoFingerprint` when none is recorded.
- Caverns' own changeset gains the step `fingerprint`, creating the append-only `caverns.fingerprint`.
  One fingerprint is stored per apply run that writes ledger rows and per baseline. `apply` logs a
  warning per difference before its first step when the live schema drifted from the last fingerprint.
  The watched schemas are those of the latest baseline's fingerprint, else every schema but the system's
  and Caverns' own, read again each time; a baseline without `schemas` takes the default.
- The baseline's fingerprint is redefined: the hash of Infinite's wider fingerprint.
- **Upgrade:** a database installed by Phase 1 code must run `install()` again, which adds the
  `fingerprint` step; until then `preflight`, `apply`, `baseline` and `drift` raise `LedgerNotInstalled`.

### Phase 1 — Nozdormu

The migration ledger, as a library (no CLI yet; that is Phase 2):

- `Step` and `Changeset` (from a list or a directory of `.sql` files, with optional `.check.sql` checks);
  a SHA-256 checksum over the normalised SQL.
- The ledger, `caverns.ledger`: append-only (triggers reject UPDATE, DELETE and TRUNCATE), created by
  Caverns' own changeset through `install(connection)` and recorded as its first row.
- `preflight`: every step is `applied`, `pending`, `unknown` or `conflict`, decided by the ledger first
  and then by the step's check, in a read-only transaction.
- `apply`: one transaction and one ledger row per step under an advisory lock; a failure is rolled back,
  recorded as a `failed` row and raised as `StepFailed`; a `conflict` or `unknown` step refuses the run
  unless acknowledged with `reapply` or `accept`.
- `baseline`: adopts an existing database with one `baseline` row and a schema fingerprint.
- Any DB-API 2.0 connection with autocommit off (psycopg 3 and psycopg2 are tested); the package imports no
  driver and has no runtime dependency. Errors are in `caverns_of_time.errors`.
- `psycopg2-binary` joins the `dev` extra; the database tests run once per driver.

### Phase 0 — Development process

No product code. The development process is ported from an existing project and adapted to this
repository:

- `CLAUDE.md`: four operating principles, nine hard rules, the ask-first list.
- Agents (`implementer`, `reader`, `reviewer`, `scribe`), the session-start and post-edit hooks,
  `.claude/settings.json`, three path rules.
- The development skill: a routing table over six references and three workflows, ten guidance evals,
  and the command skills `verify`, `review-diff`, `db-change`, `guidance-change`.
- Package skeleton (`caverns_of_time`, version only), `dev_tools/` with the verify command and the
  conventions, guidance-integrity and docs-sync checkers, and their tests.
- A PostgreSQL 18 test instance for every environment: Docker locally and in cloud sessions, a service
  container in CI, a compose service in the dev container. The verify command and CI require it.
- Pre-commit hooks, gitleaks, and three CI workflows (pre-commit, docs sync, tests), each with one check
  to require on `main`; mypy is strict and gating.
