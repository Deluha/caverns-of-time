"""Adopting an existing database end to end: a made-up consumer's tuple-style changeset, run through an adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from caverns_of_time import chromie, infinite, nozdormu
from caverns_of_time.nozdormu import Changeset, Status, Step

SCHEMA = "nozdormu_test"
# The consumer's own format: (label, SQL, check). The first two exist before adoption, the rest are new.
STEPS = [
    (
        "001_schema",
        f"CREATE SCHEMA {SCHEMA}",
        f"SELECT to_regnamespace('{SCHEMA}') IS NOT NULL",
    ),
    (
        "002_customers",
        f"CREATE TABLE {SCHEMA}.customers (id int PRIMARY KEY, name text NOT NULL)",
        f"SELECT to_regclass('{SCHEMA}.customers') IS NOT NULL",
    ),
    (
        "003_orders",
        f"CREATE TABLE {SCHEMA}.orders (id int PRIMARY KEY, customer_id int REFERENCES {SCHEMA}.customers)",
        f"SELECT to_regclass('{SCHEMA}.orders') IS NOT NULL",
    ),
    (
        "004_order_lines",
        f"CREATE TABLE {SCHEMA}.order_lines (order_id int REFERENCES {SCHEMA}.orders, sku text NOT NULL)",
        f"SELECT to_regclass('{SCHEMA}.order_lines') IS NOT NULL",
    ),
]
ADOPTED = [label for label, _, _ in STEPS[:2]]
NEW = [label for label, _, _ in STEPS[2:]]


def to_changeset(name: str, steps: list[tuple[str, str, str]]) -> Changeset:
    """The adapter: what a consumer writes in its own repository to hand its format to Nozdormu."""
    return Changeset(name, [Step(label, sql, check) for label, sql, check in steps])


def _create_existing_objects(conn: Any) -> None:
    """Build what the live database already has, outside Caverns, and commit it."""
    with conn.cursor() as cursor:
        for _, sql, _ in STEPS[:2]:
            cursor.execute(sql)
    conn.commit()


def _statuses(conn: Any, changeset: Changeset) -> list[tuple[str, Status]]:
    return [(s.step.label, s.status) for s in nozdormu.preflight(conn, changeset)]


@pytest.mark.db
def test_a_tuple_changeset_is_adopted_through_an_adapter(ledger_conn: Any) -> None:
    changeset = to_changeset("adoption_app", STEPS)
    _create_existing_objects(ledger_conn)
    nozdormu.install(ledger_conn)

    nozdormu.baseline(ledger_conn, changeset, through=ADOPTED[-1], schemas=[SCHEMA])
    assert _statuses(ledger_conn, changeset) == [
        ("001_schema", Status.APPLIED),
        ("002_customers", Status.APPLIED),
        ("003_orders", Status.PENDING),
        ("004_order_lines", Status.PENDING),
    ]

    assert [e.label for e in nozdormu.apply(ledger_conn, changeset)] == NEW
    assert {status for _, status in _statuses(ledger_conn, changeset)} == {Status.APPLIED}
    assert nozdormu.apply(ledger_conn, changeset) == []

    report = infinite.drift(ledger_conn, changeset)
    assert report.differences == ()
    assert report.disagreements == ()

    rows = nozdormu.history(ledger_conn, changeset="adoption_app")
    assert [(e.label, e.outcome) for e in reversed(rows)] == [
        *[(label, "baseline") for label in ADOPTED],
        *[(label, "applied") for label in NEW],
    ]


@pytest.mark.db
def test_the_same_adoption_through_the_cli_with_a_directory(
    ledger_conn: Any, db_dsn: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "adoption_app"
    directory.mkdir()
    for label, sql, check in STEPS:
        (directory / f"{label}.sql").write_text(sql, encoding="utf-8")
        (directory / f"{label}.check.sql").write_text(check, encoding="utf-8")
    _create_existing_objects(ledger_conn)
    dsn = ["--dsn", db_dsn]
    for argv in (
        ["install", *dsn],
        ["baseline", str(directory), "--through", ADOPTED[-1], "--schema", SCHEMA, "--yes", *dsn],
        ["apply", str(directory), "--yes", *dsn],
        ["status", str(directory), *dsn],
    ):
        code = chromie.main(argv)
        captured = capsys.readouterr()
        assert (argv[0], code, captured.err) == (argv[0], 0, "")
    assert all(label in captured.out for label in NEW)
    assert [e.label for e in nozdormu.history(ledger_conn, changeset="adoption_app")][:2] == NEW[::-1]
