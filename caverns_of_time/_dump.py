"""The baseline schema dump: reading a plain-format `pg_dump` file, deciding whether Timewalking may restore it and
storing it.

Input: a dump file's path or its text. Output: the dump as text, the statements in it that no restore may run, the
text a restore runs, the dump's checksum and its row in `caverns.schema_dump`. Only `record` touches a database (the
cursor it is given); the statements are read with the lexer of `_sql`. Not public: Nozdormu's `baseline` and
Timewalking's `record_dump` store the dump, Chromie's `baseline --dry-run` loads it to refuse what the real run would,
and Timewalking restores it. Contract: `caverns_of_time/README.md`.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import Path

from caverns_of_time._connection import Cursor
from caverns_of_time._sql import (
    Kind,
    Statement,
    Token,
    remove_outside_quotes,
    rollback_verb,
    split,
    without_bom,
)
from caverns_of_time.errors import BaselineRefused, ChangesetError

__all__ = ["RESTRICT_LINE", "checksum", "load", "problems", "read", "record", "restorable"]

# pg_dump 18 brackets a dump with `\restrict KEY` and `\unrestrict KEY`: the only psql commands a dump may hold
RESTRICT_LINE = re.compile(r"^\\(?:un)?restrict[ \t]+\S+\r?$", re.MULTILINE)
_CUSTOM_FORMAT = b"PGDMP"
_OWN_SCHEMA = "caverns"
# The settings that switch the session's role, by name, with what a refusal calls them
_ROLE_SETTINGS = {"role": "ROLE", "session_authorization": "SESSION AUTHORIZATION"}
_INSERT_SCHEMA_DUMP_SQL = "INSERT INTO caverns.schema_dump (version, dump, checksum) VALUES (%s, %s, %s)"


def read(path: Path) -> str:
    """The dump file's text, as written.

    Raises `ValueError` for a custom-format dump (`PGDMP`), a file that is not UTF-8 and one holding a NUL byte
    (PostgreSQL cannot store it in text); `OSError` propagates.
    """
    data = path.read_bytes()
    if data.startswith(_CUSTOM_FORMAT):
        raise ValueError("a custom-format dump; supply a plain-format dump (pg_dump --format=plain)")
    if b"\x00" in data:
        raise ValueError("the dump holds a NUL byte; supply a plain-format text dump")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("the dump is not UTF-8; supply a UTF-8 plain-format dump") from error


def load(path: object) -> str:
    """The text of a dump file, scanned; `BaselineRefused` (naming the file, not its text) if unusable.

    *path* must be a `pathlib.Path`: `ChangesetError` for anything else, a bare string included.
    """
    if not isinstance(path, Path):
        raise ChangesetError(f"dump must be a pathlib.Path, not a {type(path).__name__}; wrap the path in Path(...)")
    try:
        text = read(path)
    except ValueError as error:
        raise BaselineRefused(f"cannot use dump {path.name!r}: {error}") from error
    except OSError as error:
        raise BaselineRefused(f"cannot read dump {path.name!r}: {error.strerror or type(error).__name__}") from error
    if found := problems(text):
        raise BaselineRefused(f"dump {path.name!r} cannot be restored: {'; '.join(found)}")
    return text


def record(cursor: Cursor, version: int, dump: str) -> None:
    """Store *dump* verbatim, with its checksum, at ledger *version*: the one writer of `caverns.schema_dump`."""
    cursor.execute(_INSERT_SCHEMA_DUMP_SQL, (version, dump, checksum(dump)))


def restorable(dump: str) -> str:
    """The dump without a byte-order mark and its `\\restrict` and `\\unrestrict` lines: the text a restore runs.

    Such a line inside a quote, a dollar quote or a comment is part of what it is in, and stays.
    """
    return remove_outside_quotes(without_bom(dump), RESTRICT_LINE)


def problems(dump: str) -> list[str]:
    """Why a restore may not run *dump*, one fixed reason per offending statement, numbered; empty when it may.

    Refused: a statement the lexer cannot read (an unterminated quote or comment, a psql meta-command other than
    the restrict lines), data (`COPY`, `INSERT`), `CREATE SUBSCRIPTION`, a user mapping, a `caverns` schema and a
    switch of role (`SET ROLE`, `SET SESSION AUTHORIZATION` and the generic `SET session_authorization`, the setting's
    name a word or a quoted identifier, with or without `SESSION` / `LOCAL`, and their `RESET`: the restore would run
    as another role) and the end of the transaction (`COMMIT`, `END`, `ROLLBACK`, `ABORT`, `PREPARE TRANSACTION`: what
    ran before it would stay when the restore fails; `ROLLBACK TO` a savepoint is allowed, as are `COMMIT PREPARED` and
    `ROLLBACK PREPARED`, which PostgreSQL itself rejects inside a transaction). The scan reads statements: a
    `set_config('role', ...)` call inside a `SELECT` is not caught (`pg_dump` never writes one). A reason never quotes
    the dump beyond the statement's leading keywords.
    """
    found = []
    for number, statement in enumerate(split(restorable(dump)), start=1):
        if reason := _reason(statement):
            found.append(f"statement {number}: {reason}")
    return found


def checksum(dump: str) -> str:
    """SHA-256 hex of the dump's UTF-8 bytes as stored (line endings and whitespace are kept)."""
    return hashlib.sha256(dump.encode("utf-8")).hexdigest()


def _reason(statement: Statement) -> str | None:
    """Why this statement may not be restored, else None."""
    if statement.broken:
        return statement.broken
    if role := _role_switch(statement.tokens[:4]):
        return f"{role} (the restore would run as another role)"
    if ending := _transaction_end(statement):
        return f"{ending} (it would end the restore's transaction)"
    words = [token.keyword for token in statement.tokens[:3]]
    if words[:1] in (["COPY"], ["INSERT"]):
        return f"{words[0]} (data)"
    if words[:2] == ["CREATE", "SUBSCRIPTION"]:
        return "CREATE SUBSCRIPTION"
    if words[:1] in (["CREATE"], ["ALTER"]) and words[1:] == ["USER", "MAPPING"]:
        return f"{words[0]} USER MAPPING"
    if words[:2] == ["CREATE", "SCHEMA"] and _schema_name(statement) == _OWN_SCHEMA:
        return f"CREATE SCHEMA {_OWN_SCHEMA}"
    return None


def _transaction_end(statement: Statement) -> str | None:
    """The statement that ends the transaction it runs in, named by its leading keywords, else None."""
    tokens = statement.tokens[:3]
    words = [token.keyword for token in tokens]
    if words[:2] == ["COMMIT", "PREPARED"]:
        return None
    if words[:1] in (["COMMIT"], ["END"]):
        return words[0]
    # Only a string after it: `PREPARE transaction AS ...` prepares a statement of that name
    if words[:2] == ["PREPARE", "TRANSACTION"] and len(tokens) > 2 and tokens[2].kind is Kind.STRING:
        return "PREPARE TRANSACTION"
    return rollback_verb(statement)


def _role_switch(tokens: Sequence[Token]) -> str | None:
    """The statement that switches the session's role, named by its verb and target, else None.

    *tokens* are the statement's first four: `SET [SESSION | LOCAL] ROLE`, `SET [SESSION | LOCAL] SESSION
    AUTHORIZATION`, the generic forms of the two settings (`SET [SESSION | LOCAL] session_authorization TO ...`, a word
    or a quoted identifier such as `"role"`) and the same after `RESET`.
    """
    verb = tokens[0].keyword if tokens else ""
    if verb not in ("SET", "RESET"):
        return None
    rest = tokens[1:]
    after = rest[1].keyword if len(rest) > 1 else ""
    if verb == "SET" and rest and rest[0].keyword in ("SESSION", "LOCAL") and after != "AUTHORIZATION":
        rest = rest[1:]  # the modifier; `SET SESSION AUTHORIZATION` has none
    if len(rest) >= 2 and rest[0].keyword == "SESSION" and rest[1].keyword == "AUTHORIZATION":
        return f"{verb} SESSION AUTHORIZATION"
    name = ((rest[0].identifier if rest else None) or "").lower()  # a setting's name is case-insensitive
    return f"{verb} {_ROLE_SETTINGS[name]}" if name in _ROLE_SETTINGS else None


def _schema_name(statement: Statement) -> str | None:
    """The name `CREATE SCHEMA` creates: after `IF NOT EXISTS`, the role's after `AUTHORIZATION`; None if absent."""
    rest = list(statement.tokens[2:])
    if [token.keyword for token in rest[:3]] == ["IF", "NOT", "EXISTS"]:
        rest = rest[3:]
    if rest and rest[0].keyword == "AUTHORIZATION":
        rest = rest[1:]
    return rest[0].identifier if rest else None
