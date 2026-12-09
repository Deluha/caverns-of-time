# Adopting Caverns of Time

For a project that already has a PostgreSQL database and its own migration files or runner. Two paths:

| Path | Use when | Integration point |
|---|---|---|
| A directory of SQL files | you have, or can keep, one `.sql` file per change | the `chromie` command |
| An existing Python runner | you already have a runner and want to keep it | the library API, through an adapter in your repository |

## Install

```bash
pip install "caverns-of-time[cli]==0.1.0"
```

Python 3.11 or newer; PostgreSQL 18 is the tested version. The library alone (no extra) imports no driver:
you pass it a connection. The `cli` extra brings psycopg 3 for `chromie`.

## Connection

Put the connection string in the environment, not in `--dsn` (it would land in shell history and the process list):

```bash
export CAVERNS_DSN="postgresql://runner@db.example/app"
```

The connection must be direct or go through a session-mode pooler. A transaction-mode pooler is not supported:
Caverns takes session advisory locks (`caverns_of_time/README.md`, "A step outside a transaction").

## Privileges

Run `chromie install` as the role that will own the schema `caverns`. It revokes every privilege of `PUBLIC` on
the schema, so only the owner and the roles you grant to can use the ledger. Grants a role needs to run `apply`
and `baseline` (and the epoch functions), exactly as `caverns_of_time/README.md` ("Nozdormu, privileges") states:

```sql
GRANT USAGE ON SCHEMA caverns TO runner;
GRANT SELECT, INSERT ON caverns.ledger, caverns.fingerprint, caverns.epoch, caverns.epoch_source,
    caverns.epoch_row, caverns.epoch_deletion, caverns.acknowledgement, caverns.drift, caverns.step_archive, caverns.schema_dump TO runner;
GRANT SELECT, INSERT, UPDATE, DELETE ON caverns.epoch_table TO runner;  -- the mutable registry
GRANT DELETE ON caverns.epoch_row TO runner;                           -- `delete` removes a deleted epoch's rows
```

Reading (`status`, `drift`, `log`) needs `USAGE` and `SELECT` only. The append-only triggers guard against
mistakes, not against the schema's owner or a superuser, who can drop or disable them.

## Writing steps

Each `*.sql` file of the directory (not its sub-directories) is one step, run in file-name order and labelled
with the file name minus `.sql`.

- Schema-qualify every object (`CREATE TABLE app.orders ...`). Steps run under the connection's own
  `search_path`, which Caverns does not pin.
- No secrets in step SQL. Every step's SQL is archived for good and its errors are recorded, as stored.
- Add a new file rather than edit an applied one: an edited step is a `conflict` and refuses the run.
- Optional check: `<label>.check.sql` next to `<label>.sql`, one statement returning one boolean row, true when
  the effect is already present.
- `CREATE INDEX CONCURRENTLY` (and other statements PostgreSQL refuses in a transaction): start the file with
  the line `-- caverns:no-transaction`, hold exactly one statement and add a check.

```
migrations/
  001_orders.sql
  001_orders.check.sql
  002_orders_idx.sql        -- first line: -- caverns:no-transaction
```

## Writing an adapter

For an existing Python runner. The adapter lives in your repository, not in this package; it converts your
steps into Caverns' model and calls the library.

```python
from caverns_of_time import nozdormu


def to_changeset(name: str, steps: list[tuple[str, str, str | None]]) -> nozdormu.Changeset:
    """Turn (label, sql, check) tuples into a Caverns changeset."""
    return nozdormu.Changeset(name, [nozdormu.Step(label, sql, check) for label, sql, check in steps])


def run(conn: nozdormu.Connection, steps: list[tuple[str, str, str | None]]) -> None:
    changeset = to_changeset("app", steps)
    nozdormu.install(conn)  # once, as the schema's owner
    for status in nozdormu.preflight(conn, changeset):  # writes nothing
        print(status.step.label, status.status.value)
    nozdormu.apply(conn, changeset)  # refuses on drift, conflict and risky SQL unless told otherwise
```

`apply(conn, changeset, *, reapply=(), accept=(), acknowledge=(), on_drift="refuse", lock_timeout=5.0)`: the
keyword arguments name steps to run again, record without running, or run although Murozond flags them; `on_drift="warn"`
proceeds past drift and records it. Details: `caverns_of_time/README.md`.

## Taking the baseline

A database that already holds your changes is adopted once, by baseline: it records the steps as applied and
runs nothing. Do it as the owner of the consuming project, after the adoption pull request has merged, in a quiet
window, not from CI.

```bash
chromie install
pg_dump --schema-only --no-owner --no-privileges --no-subscriptions --exclude-schema=caverns --format=plain > baseline.sql
chromie baseline migrations --dump baseline.sql --dry-run   # shows the steps and schemas, records nothing
chromie baseline migrations --dump baseline.sql             # asks to confirm; --yes when unattended
```

- `--through LABEL` records only the steps up to that one, when part of the changeset does not exist yet.
- `--schema NAME` (repeatable) narrows the watched schemas; the default is every schema but `pg_*`,
  `information_schema` and `caverns`.
- The dump must not carry secrets (a default value, a comment or a function body): it is kept for good.
- A wrong baseline cannot be undone: the ledger is append-only. Check the dry run.

## Day to day

| Command | Does |
|---|---|
| `chromie status DIR` | status of each step: applied, pending, conflict, unknown, before_baseline |
| `chromie apply DIR` | shows the plan, asks to confirm, runs the pending steps; `--yes` unattended, `--dry-run` plan only |
| `chromie drift [DIR]` | compares the live schema with the last recorded fingerprint |
| `chromie log` | the ledger, newest first |

`apply` also takes `--reapply LABEL`, `--accept LABEL`, `--acknowledge LABEL` (repeatable), `--on-drift refuse|warn`
and `--lock-timeout SECONDS`. Exit codes: 0 done, nothing to do, a dry run or a declined confirmation; 1 a
finding (`apply` a step failed, `status` a step still open, `drift` a difference or a disagreement); 2 usage,
environment or a refusal (`apply` refuses on drift by default).

## Epochs (later)

Optional and not needed at adoption. Epochs snapshot opted-in tables at a ledger version; see
`caverns_of_time/README.md` for `epochs.register` and `epochs.snapshot`. Version 0.1 has no CLI command to
register or snapshot; use the library.

## See also

- `README.md`: overview.
- `caverns_of_time/README.md`: the package contract.
- `SECURITY.md`: reporting a vulnerability.
