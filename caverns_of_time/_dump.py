"""The baseline schema dump: reading a plain-format `pg_dump` file and deciding whether Timewalking may restore it.

Input: a dump file's path or its text. Output: the dump as text, the statements in it that no restore may run, the
text a restore runs and the dump's checksum. Nothing is run and no database is touched; the statements are read with
the lexer of `_sql`. Not public: Nozdormu's `baseline` stores the dump and Timewalking restores it. Contract:
`caverns_of_time/README.md`.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from caverns_of_time._sql import Statement, split

__all__ = ["RESTRICT_LINE", "checksum", "problems", "read", "restorable"]

# pg_dump 18 brackets a dump with `\restrict KEY` and `\unrestrict KEY`: the only psql commands a dump may hold
RESTRICT_LINE = re.compile(r"^\\(?:un)?restrict[ \t]+\S+\r?$", re.MULTILINE)
_CUSTOM_FORMAT = b"PGDMP"
_OWN_SCHEMA = "caverns"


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


def restorable(dump: str) -> str:
    """The dump without its `\\restrict` and `\\unrestrict` lines: the text a restore runs."""
    return RESTRICT_LINE.sub("", dump)


def problems(dump: str) -> list[str]:
    """Why a restore may not run *dump*, one fixed reason per offending statement, numbered; empty when it may.

    Refused: a statement the lexer cannot read (an unterminated quote or comment, a psql meta-command other than
    the restrict lines), data (`COPY`, `INSERT`), `CREATE SUBSCRIPTION`, a user mapping and a `caverns` schema. A
    reason never quotes the dump beyond the statement's leading keywords.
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


def _schema_name(statement: Statement) -> str | None:
    """The name `CREATE SCHEMA` creates: after `IF NOT EXISTS`, the role's after `AUTHORIZATION`; None if absent."""
    rest = list(statement.tokens[2:])
    if [token.keyword for token in rest[:3]] == ["IF", "NOT", "EXISTS"]:
        rest = rest[3:]
    if rest and rest[0].keyword == "AUTHORIZATION":
        rest = rest[1:]
    return rest[0].identifier if rest else None
