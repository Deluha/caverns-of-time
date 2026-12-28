# Caverns of Time — Roadmap

The planned scope of the next release. `RELEASE_NOTES.md` records what shipped; this file records
what is planned. A release's section leaves this file in the release's last phase. Owner decisions are dated.

v0.1.0 shipped on 2026-12-09 and v0.1.1 is prepared (`RELEASE_NOTES.md`); their decisions are in the git history of
this file. No next release scope is approved yet: the candidates are below.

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

## v0.1.1 — for the owner to ratify

Each item was decided by the session under the owner's delegation, 2026-12-28; for the owner to ratify.

- P7, snapshot locks: `LOCK TABLE` needs table-level `SELECT` on each registered table, so a role with column-level
  grants only, which v0.1.0 accepted, is now refused: an exception to the patch rule (a patch refuses what the previous
  release accepted only where the old result contradicts the documentation or could never work).
- P7, snapshot locks: a schema rename and most `ATTACH PARTITION` do not wait for a snapshot; documented as
  limitations, no new refusal.
- P9, rebuild settings: the session user and role are put back between runs, with the settings.
- P9, rebuild settings: the reset assumes one session per run, as the CLI gives. A history of runs applied on one
  connection, where a later run relied on an earlier run's `SET`, rebuilds differently unless the value is set on the
  scratch session first.
- Phase 10: `COPY ... TO STDOUT` in a step is refused too, like `COPY ... FROM STDIN`.
- Phase 12, baseline dump: besides `COMMIT`, a dump with `END`, `ROLLBACK`, `ABORT` or `PREPARE TRANSACTION` is refused
  when it is loaded.
- Phase 12, baseline dump: a dump v0.1.0 already stored cannot be replaced, so `timewalk` restores it as before
  (documented).

Open question for the owner: `README.md`, "Stability", says a patch release never breaks the public surface, while the
patch rule let v0.1.1 refuse some things v0.1.0 accepted. The promise is unchanged; its wording is the owner's call.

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
