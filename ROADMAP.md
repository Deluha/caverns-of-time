# Caverns of Time — Roadmap

The planned scope of the next release. `RELEASE_NOTES.md` records what shipped; this file records
what is planned. A release's section leaves this file when the release is tagged. Owner decisions are dated.

v0.1.0 shipped on 2026-12-09 (`RELEASE_NOTES.md`); its decisions are in the git history of this file. The
next release is v0.1.1, below.

## Scope rules (owner decisions, 2026-11-22)

- **Generic core (D1).** No consumer's name, schema, table or convention enters the package. A consumer
  integrates through an adapter that lives in the consumer's repository. Extended by the owner,
  2026-11-23: no consuming project is named anywhere in the repository.
- **Run-level snapshots (D2).** History is captured as Epochs: whole-table snapshots taken on demand.
  No row-level triggers in v0.1.
- **Wrap, not replace (D3).** Caverns defines its own `Step` (label, SQL or file, optional check) and
  accepts a changeset from a Python list or a directory of files. A consumer's existing runner keeps its
  flow and calls Nozdormu for apply and record. The ledger starts at adoption with one baseline entry.
- **Real database in tests (D4).** Database behaviour is tested against a real PostgreSQL, never a mock:
  a throwaway service container in CI, a local instance in development. The done gate requires the
  database tests to have run; a skipped database test fails the gate.
- **PostgreSQL 18.** CI tests against PostgreSQL 18. No version matrix until a second project adopts the
  tool.
- **Never a production database.** No test, workflow or development session connects to a consumer's
  live database. Applying to a live database is always the consumer owner's own run.
- **Delivery.** One pull request per phase, several commits each. Each phase lists what the owner
  confirms before its code is written.

## Running a phase

One development session per phase, in order. A phase starts only when the previous phase's pull request
is merged. Kick-off prompt: "Implement Phase N of `ROADMAP.md` following its Running a phase section."

1. **Read.** This file, `CLAUDE.md` and the development skill (both exist from Phase 0 on).
2. **Sign-off first.** Present the phase's sign-off items to the owner as concrete proposals (table
   layouts, signatures, CLI output samples) and wait for confirmation before writing code. Record each
   confirmed decision under the phase, dated, in the phase's first commit.
3. **Implement.** One commit per table row, in order, each passing the verify command.
4. **Review.** The `reviewer` agent reviews the whole phase diff before the pull request opens; its
   findings are fixed in further commits and reviewed again.
5. **Deliver.** One pull request for the phase; the phase's Status row names it ("In review"). The next
   phase's first commit sets the previous row to "Merged". Each phase adds its entry to one
   "vX.Y.Z — in development" section at the top of `RELEASE_NOTES.md`; the release's last phase turns it into
   the release entry and removes the release's section from this file.
6. **Stay in scope.** The scope rules bind every phase. A phase that finds an agreed item infeasible, or
   needs something not listed here, stops and asks the owner; it never narrows or widens scope itself.

## v0.1.1 — Corrections

Makes v0.1.0 do what its documentation says. No new commands or parameters, and no change to the ledger schema,
the checksum, the fingerprint format or the epoch layout. Scope approved by the owner, 2026-12-23.

### Status

| Phase | Status | Pull request |
|---|---|---|
| 9 — Guard and SQL reading | Merged | [#14](https://github.com/Deluha/caverns-of-time/pull/14) |
| 10 — Ledger and concurrency | Merged | [#19](https://github.com/Deluha/caverns-of-time/pull/19) |
| 11 — Epochs and drift reads | Merged | [#20](https://github.com/Deluha/caverns-of-time/pull/20) |
| 12 — CLI, Timewalking and release | Planned | |

### Sign-off decisions (owner, 2026-12-23: P1–P10 confirmed; P5, P6 and P8 amended the same day)

| # | Phase | Item | Decision |
|---|---|---|---|
| P1 | All | Patch rule | v0.1.1 may refuse something v0.1.0 accepted only where the old result contradicts the documentation or could never work. |
| P2 | 9 | Destructive list | The forms in Phase 9 commit 2 are added (the `MERGE` form added by the owner on 2026-12-23). The documentation calls `DELETE` and `DROP COLUMN` destructive but lists every other `CREATE` as `safe`; that row is corrected. |
| P3 | 9 | Property tests | `hypothesis` joins the `dev` extra; no runtime dependency. |
| P4 | 10 | Lock for a run | `apply` holds one session lock for the whole run, polled in short transactions. No run identifier is needed; a second runner may time out during a long run. Transaction-mode poolers are already unsupported. |
| P5 | 10 | `ROLLBACK` in a step | Refused; `ROLLBACK TO SAVEPOINT` stays allowed. `BEGIN` and `COMMIT` are documented in v0.1.1; refusing them is proposed for v0.2. |
| P6 | 10, 12 | Byte-order mark | Ignored wherever the SQL is read or run: the guard, the `no-transaction` marker, the dump check and the execution. The checksum and the stored text keep it: removing it on load would turn a baselined file into a `conflict`. |
| P7 | 11 | Snapshot locks | Every registered table is locked in `ACCESS SHARE` for the whole copy, so a change that needs `ACCESS EXCLUSIVE` on any of them waits longer. `LOCK TABLE` needs table-level `SELECT`, so a role with column-level grants only is now refused: an exception to P1 (decided by the session under the owner's delegation, 2026-12-28; for the owner to ratify). A schema rename and most `ATTACH PARTITION` do not wait: documented as limitations, no new refusal (same delegation). |
| P8 | 11 | Size limit | `max_bytes` counts inheritance children, which can refuse a snapshot that passed before: an explicit exception to P1. Raising `max_bytes` is the way out. |
| P9 | 12 | Rebuild settings | Session settings are reset after each ledger row that has a fingerprint, which marks the end of a run; within a run they carry over, as in a live run. A run that stored no fingerprint (for example, after a lost connection) is documented as a limitation. Added: the session user and role are put back too (decided by the session under the owner's delegation, 2026-12-28; for the owner to ratify). |
| P10 | 12 | Dry run | `baseline --dry-run` with a missing dump exits 2, as the real run does. |

Decided by the session under the owner's delegation, 2026-12-28; for the owner to ratify (Phase 12, baseline dump):
besides `COMMIT`, a dump with `END`, `ROLLBACK`, `ABORT` or `PREPARE TRANSACTION` is refused when it is loaded; a dump
v0.1.0 already stored cannot be replaced, so `timewalk` restores it as before (documented). P9's reset assumes one
session per run, as the CLI gives: a history of runs applied on one connection, where a later run relied on an earlier
run's `SET`, rebuilds differently unless the value is set on the scratch session first (for the owner to ratify).

### Phase 9 — Guard and SQL reading

First, because Phase 10 uses the same SQL splitter.

| Commit | Content |
|---|---|
| 1 | The splitter reads `AS case` inside a `BEGIN ATOMIC` body correctly, so a following `DROP TABLE` is seen. |
| 2 | `CREATE TABLE ... AS WITH d AS (DELETE ...) SELECT ...` and `ALTER TABLE ONLY (name) DROP COLUMN` are rated `destructive`; so is a `MERGE` with a `DELETE` action in such a `WITH` (added by the owner, 2026-12-23). |
| 3 | Property-based tests for the splitter, the classifier and the checksum. |
| 4 | Docs: the known scans and rewrites rated `safe`; release notes. |

### Phase 10 — Ledger and concurrency

| Commit | Content |
|---|---|
| 1 | Waiting for Caverns' lock no longer deadlocks with `CREATE INDEX CONCURRENTLY`. |
| 2 | A second runner no longer reads a run in progress as drift, or reports a false `unknown`. Two-runner tests. |
| 3 | An error at commit or after `SET ROLE` leaves a `failed` row. A lost connection raises the documented error. |
| 4 | Refused before running: a `ROLLBACK` of the step's transaction, `COPY ... FROM STDIN`, and a check with several statements. `COPY ... TO STDOUT` is refused too (decided by the session under the owner's delegation, 2026-12-28; for the owner to ratify). |
| 5 | Two concurrent first installs record each own step once. `install` refuses a ledger table without its triggers. A step file or a schema dump with a byte-order mark runs. |
| 6 | Guard: a comma inside `[ ]` no longer splits an `ALTER TABLE` action, so `ADD COLUMN ... DEFAULT ARRAY[x, y] UNIQUE` is rated `lock_hazard`, as documented (added by the owner, 2026-12-23). |
| 7 | Docs: `COMMIT` in a step, checks that read a table from an earlier pending step; the four scans rated `safe` that the v0.2 guard candidate names, as known limitations (added by the owner, 2026-12-23); release notes. |

### Phase 11 — Epochs and drift reads

| Commit | Content |
|---|---|
| 1 | A snapshot locks every registered table before its first read, so a concurrent `TRUNCATE`, rename or column drop cannot corrupt it. Change-during-snapshot tests. |
| 2 | `as_of`, `diff` and the fingerprint each read from one consistent view. |
| 3 | `max_bytes` counts inheritance children. A `\u0000` in JSON is refused by table and column name. |
| 4 | Docs: number precision, `diff` blind spots and memory use, what drift does not cover; release notes. |

### Phase 12 — CLI, Timewalking and release

| Commit | Content |
|---|---|
| 1 | A malformed `--dsn` or `--scratch-dsn` never prints the password. A non-UTF-8 terminal or a closed pipe no longer turns success into exit 2. `baseline --dry-run` refuses a missing dump. |
| 2 | A rebuild resets session settings between runs, keeps a `\restrict` line inside a function body and refuses a dump that ends its own transaction. |
| 3 | v0.1.1 release: version, release notes, stale lines in `README.md` and `SECURITY.md`, the `public` schema limitation; this section removed. |

## v0.2 — Candidates (scope not approved)

- Fingerprint: a new format covering partitions, `NO INHERIT`, security-related view options and dotted names,
  with an upgrade path.
- Fingerprint, in the same new format (proposed 2026-12-26): grants. Privileges on schemas, tables, columns,
  sequences and functions, and default privileges. A service with one database per customer compares
  fingerprints across databases that must be identical; today two of them can differ in who may read or change a
  table and still match. Role names may differ between such databases, so the caller can map each role to a
  neutral name, which grants and the roles of a policy then use. Only role names are read, never a password.
  Open: whether object owners are covered, and how the mapping is given.
- Timewalking: no false differences for `varchar` columns with a `CHECK ... IN` list.
- Guard: flag the remaining scans and rewrites; refuse all transaction control. The scans include (added by the
  owner, 2026-12-23): a `NOT VALID` constraint validated in the same step; `ADD COLUMN` with a virtual generated
  column and `NOT NULL`; `ALTER CONSTRAINT ... ENFORCED` on a foreign key; and a foreign key added to a table
  created and filled in the same step, which reads the referenced table.
- Epochs: exact decimals; streaming `diff` and `as_of`.
- CLI: JSON output when a prompt is declined.
- Twin (added by the owner, 2026-12-23): show today's data as if one import or step had never run. The live
  database is only read; a scratch database gets a starting epoch's schema and rows, then every later applied
  step except the unwanted one. A control run that leaves nothing out shows what the recorded history cannot
  explain. Open: how a load must be recorded, how a step is linked to its input (may touch the ledger schema or
  the epoch layout), what happens when the control run does not match today's data, and the name.

## Later

- Row-level history by trigger for slowly changing tables.
- A PostgreSQL version matrix.
- Rollback (down) steps.
- Epochs: snapshot of a subset of tables, a key filter on `as-of`, export and restore of an epoch,
  keep-last-N retention, batched snapshots.
- Fingerprint coverage of sequences, other types, extensions, storage options and publications;
  `drift --accept`.
- Ledger tamper evidence: a hash chain over the rows and a `chromie verify`.
- A run identifier tying one apply's ledger rows, fingerprint and drift record together.

Not planned: expand-and-contract orchestration, declarative schema diff, OpenTelemetry hooks, shell
completion, mutation testing, a separate SBOM.
