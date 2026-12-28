"""The baseline dump scanner (`_dump`), pure: what a restore may run, and the file reader."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from caverns_of_time import _dump
from caverns_of_time._sql import META_COMMAND, UNTERMINATED

TOKEN = "fixture"  # pg_dump writes a random token here
ROLE_NOTE = " (the restore would run as another role)"
# What `pg_dump --schema-only --no-owner --no-privileges --format=plain` writes (PostgreSQL 18), in short.
REALISTIC = f"""--
-- PostgreSQL database dump
--

\\restrict {TOKEN}

SET statement_timeout = 0;
SET client_encoding = 'UTF8';
SELECT pg_catalog.set_config('search_path', '', false);

CREATE SCHEMA app;

CREATE TABLE app.users (
    id integer NOT NULL,
    note text DEFAULT 'a;b'::text,
    CONSTRAINT users_id_check CHECK ((id > 0))
);

CREATE FUNCTION app.touch() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO app.audit VALUES (NEW.id);
    RETURN NEW;
END;
$$;

COMMENT ON TABLE app.users IS 'it''s a table';
ALTER TABLE ONLY app.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);

\\unrestrict {TOKEN}
"""


def test_a_realistic_dump_passes() -> None:
    assert _dump.problems(REALISTIC) == []


def test_an_empty_dump_has_no_problems() -> None:
    assert _dump.problems("") == []
    assert _dump.problems("-- nothing but a comment\n") == []


def test_the_restrict_lines_are_stripped_not_refused() -> None:
    restorable = _dump.restorable(REALISTIC)
    assert "restrict" not in restorable
    assert "CREATE SCHEMA app;" in restorable
    assert _dump.restorable(f"\\restrict {TOKEN}\r\nSELECT 1;\r\n\\unrestrict {TOKEN}\r\n") == "\nSELECT 1;\r\n\n"
    assert _dump.problems(f"\\restrict {TOKEN}\nSELECT 1;\n\\unrestrict {TOKEN}") == []


@pytest.mark.parametrize(
    "line",
    ["  \\restrict key", "\\restrict", "\\restrict key extra", "\\restrictx key", "x \\restrict key", "\\connect db"],
)
def test_only_a_whole_restrict_line_is_stripped(line: str) -> None:
    assert _dump.restorable(f"{line}\nSELECT 1;\n") == f"{line}\nSELECT 1;\n"
    assert _dump.problems(f"{line}\nSELECT 1;\n") == ["statement 1: psql meta-command"]


def test_a_restrict_line_inside_a_quote_or_a_comment_is_kept() -> None:
    line = f"\\restrict {TOKEN}"
    kept = (
        f"CREATE FUNCTION f() RETURNS text LANGUAGE sql AS $body$\nSELECT '\n{line}\n';\n$body$;\n"
        f"COMMENT ON TABLE t IS 'a\n{line}\n';\n"
        f'CREATE TABLE "a\n{line}\n" ();\n'
        f"SELECT E'\\'\n{line}\n';\n"
        f"/* /* */\n{line}\n*/\n"
    )
    assert _dump.restorable(f"{line}\n{kept}{line}\n") == f"\n{kept}\n"
    assert _dump.problems(kept) == []


_ENDS = " (it would end the restore's transaction)"


@pytest.mark.parametrize(
    ("dump", "reason"),
    [
        ("COPY app.t (id) FROM stdin;", "COPY (data)"),
        ("copy app.t FROM stdin", "COPY (data)"),
        ("INSERT INTO app.t VALUES (1);", "INSERT (data)"),
        ("CREATE SUBSCRIPTION s CONNECTION 'host=x password=secret' PUBLICATION p;", "CREATE SUBSCRIPTION"),
        ("CREATE USER MAPPING FOR u SERVER s OPTIONS (password 'secret');", "CREATE USER MAPPING"),
        ("ALTER USER MAPPING FOR u SERVER s OPTIONS (SET password 'secret');", "ALTER USER MAPPING"),
        ("CREATE SCHEMA caverns;", "CREATE SCHEMA caverns"),
        ("CREATE SCHEMA IF NOT EXISTS caverns;", "CREATE SCHEMA caverns"),
        ('CREATE SCHEMA "caverns";', "CREATE SCHEMA caverns"),
        ("CREATE SCHEMA AUTHORIZATION caverns;", "CREATE SCHEMA caverns"),
        ("CREATE SCHEMA caverns AUTHORIZATION owner;", "CREATE SCHEMA caverns"),
        ("SET ROLE app;", f"SET ROLE{ROLE_NOTE}"),
        ("set role none", f"SET ROLE{ROLE_NOTE}"),
        ("SET SESSION ROLE app;", f"SET ROLE{ROLE_NOTE}"),
        ("SET LOCAL ROLE app;", f"SET ROLE{ROLE_NOTE}"),
        ("SET SESSION AUTHORIZATION app;", f"SET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ("set session authorization default;", f"SET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ("SET LOCAL SESSION AUTHORIZATION app;", f"SET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ("SET SESSION SESSION AUTHORIZATION app;", f"SET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ("RESET ROLE;", f"RESET ROLE{ROLE_NOTE}"),
        ("reset role", f"RESET ROLE{ROLE_NOTE}"),
        ("RESET SESSION AUTHORIZATION;", f"RESET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ("SET session_authorization TO app;", f"SET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ("SET LOCAL SESSION_AUTHORIZATION = app;", f"SET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ("SET SESSION session_authorization TO DEFAULT;", f"SET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ('SET "session_authorization" TO app;', f"SET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ('SET "role" TO app;', f"SET ROLE{ROLE_NOTE}"),
        ('SET LOCAL "role" = app;', f"SET ROLE{ROLE_NOTE}"),
        ('SET SESSION "ROLE" TO app;', f"SET ROLE{ROLE_NOTE}"),
        ("RESET session_authorization;", f"RESET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ('RESET "role";', f"RESET ROLE{ROLE_NOTE}"),
        ('RESET "session_authorization";', f"RESET SESSION AUTHORIZATION{ROLE_NOTE}"),
        ("SELECT 'unterminated;", UNTERMINATED),
        ("SELECT 1 /* never closed;", UNTERMINATED),
        ("\\connect other", META_COMMAND),
        ("\\.", META_COMMAND),
        ("COMMIT;", f"COMMIT{_ENDS}"),
        ("commit and chain", f"COMMIT{_ENDS}"),
        ("END;", f"END{_ENDS}"),
        ("END TRANSACTION;", f"END{_ENDS}"),
        ("ROLLBACK;", f"ROLLBACK{_ENDS}"),
        ("ROLLBACK WORK AND CHAIN;", f"ROLLBACK{_ENDS}"),
        ("ABORT;", f"ABORT{_ENDS}"),
        ("PREPARE TRANSACTION 'x';", f"PREPARE TRANSACTION{_ENDS}"),
    ],
)
def test_each_refusal(dump: str, reason: str) -> None:
    assert _dump.problems(dump) == [f"statement 1: {reason}"]


@pytest.mark.parametrize(
    "dump",
    [
        'CREATE SCHEMA "Caverns";',
        "CREATE SCHEMA caverns_other;",
        "CREATE SCHEMA app AUTHORIZATION caverns;",
        "CREATE TABLE caverns.t (id int);",
        "CREATE USER app;",
        "SET search_path = app, public;",
        "SET statement_timeout = 0;",
        "SET SESSION statement_timeout = 0;",
        "SET LOCAL lock_timeout = 0;",
        "RESET search_path;",
        "RESET ALL;",
        'SET "search_path" TO app;',
        'RESET "statement_timeout";',
        "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;",
        "SELECT 'SET ROLE app';",
        "SELECT set_config('role', 'app', false);",  # the scan reads statements: pg_dump never writes this
        "CREATE ROLE app;",
        "COMMENT ON ROLE app IS 'SET ROLE x';",
        "SELECT 'COPY';",
        "BEGIN;",
        "START TRANSACTION;",
        "SAVEPOINT s;",
        "RELEASE SAVEPOINT s;",
        "ROLLBACK TO s;",
        "ROLLBACK TO SAVEPOINT s;",
        "ROLLBACK WORK TO s;",
        "ROLLBACK TRANSACTION TO SAVEPOINT s;",
        "ROLLBACK PREPARED 'x';",  # PostgreSQL rejects both inside a transaction block itself
        "COMMIT PREPARED 'x';",
        "PREPARE p AS SELECT 1;",
        "PREPARE transaction AS SELECT 1;",
        "PREPARE transaction (int) AS SELECT $1;",
        "SELECT CASE WHEN true THEN 1 END;",
        "CREATE FUNCTION f() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1; END;",
        "CREATE PROCEDURE p() LANGUAGE plpgsql AS $$ BEGIN COMMIT; END $$;",
        "COMMENT ON TABLE t IS 'INSERT INTO x';",
        "CREATE FUNCTION f() RETURNS void LANGUAGE sql AS $$ INSERT INTO t VALUES (1) $$;",
    ],
)
def test_other_statements_are_not_refused(dump: str) -> None:
    assert _dump.problems(dump) == []


def test_every_offending_statement_is_listed_with_its_number_and_no_dump_text() -> None:
    dump = (
        f"\\restrict {TOKEN}\nSET x = 1;\nCOPY app.t (secret_column) FROM stdin;\nSELECT 1;\n"
        "CREATE SUBSCRIPTION s CONNECTION 'password=hunter2' PUBLICATION p;\nINSERT INTO app.t VALUES ('hunter2');\n"
    )
    found = _dump.problems(dump)
    assert found == ["statement 2: COPY (data)", "statement 4: CREATE SUBSCRIPTION", "statement 5: INSERT (data)"]
    assert "hunter2" not in " ".join(found) and "secret_column" not in " ".join(found)


def test_the_checksum_is_the_sha256_of_the_utf_8_bytes_as_stored() -> None:
    dump = "CREATE TABLE t ();\r\n  -- é \n"
    assert _dump.checksum(dump) == hashlib.sha256(dump.encode("utf-8")).hexdigest()
    assert _dump.checksum(dump) != _dump.checksum(dump.replace("\r\n", "\n"))  # not normalised
    assert _dump.checksum(dump) != _dump.checksum(dump.strip())
    assert len(_dump.checksum("")) == 64


def test_read_returns_the_text_as_written(tmp_path: Path) -> None:
    path = tmp_path / "dump.sql"
    path.write_bytes("SELECT 'é';\r\n".encode())
    assert _dump.read(path) == "SELECT 'é';\r\n"


def test_read_refuses_a_custom_format_dump(tmp_path: Path) -> None:
    path = tmp_path / "dump.custom"
    path.write_bytes(b"PGDMP\x01\x0e\x00")
    with pytest.raises(ValueError, match=r"custom-format dump; supply a plain-format dump \(pg_dump --format=plain\)"):
        _dump.read(path)


def test_read_refuses_a_file_that_is_not_utf_8(tmp_path: Path) -> None:
    path = tmp_path / "dump.sql"
    path.write_bytes(b"SELECT '\xe9';\n")  # Latin-1
    with pytest.raises(ValueError, match="not UTF-8"):
        _dump.read(path)


def test_read_refuses_a_nul_byte(tmp_path: Path) -> None:
    path = tmp_path / "dump.sql"
    path.write_bytes(b"CREATE TABLE t ();\x00\n")
    with pytest.raises(ValueError, match="NUL byte"):
        _dump.read(path)


def test_read_lets_an_os_error_propagate(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        _dump.read(tmp_path / "missing.sql")
