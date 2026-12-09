# Caverns of Time — Roadmap

The planned scope of the next release. `RELEASE_NOTES.md` records what shipped; this file records
what is planned. A release's section leaves this file when the release is tagged. Owner decisions are dated.

v0.1.0 shipped on 2026-12-09 (`RELEASE_NOTES.md`); its decisions are in the git history of this file. The
next release's section is added when its scope is approved.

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

## Later

- Row-level history by trigger for slowly changing tables.
- A PostgreSQL version matrix.
- Rollback (down) steps.
- Epochs: snapshot of a subset of tables, a key filter on `as-of`, export and restore of an epoch,
  keep-last-N retention, batched snapshots.
- Fingerprint coverage of grants, sequences, other types, extensions, storage options and publications;
  `drift --accept`.
- Ledger tamper evidence: a hash chain over the rows and a `chromie verify`.
- A run identifier tying one apply's ledger rows, fingerprint and drift record together.
- Property-based tests for the checksum and the classifier.

Not planned: expand-and-contract orchestration, declarative schema diff, OpenTelemetry hooks, shell
completion, mutation testing, a separate SBOM (R31).
