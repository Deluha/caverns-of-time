"""Property-based tests of the SQL splitter, Murozond's classifier and the checksum: pure, no database.

SQL is generated from fragments whose tokens or findings are stated here, so no expected answer comes from the code
under test; arbitrary text rich in the lexer's special characters covers what no fragment does. The examples are
derandomized and none are stored, so a run repeats; Hypothesis also draws constants from the loaded modules, so a
run of this file alone and a run of the whole suite try somewhat different ones.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from caverns_of_time import _sql
from caverns_of_time._sql import Kind
from caverns_of_time.murozond import Risk, classify
from caverns_of_time.nozdormu import Step

# Put on each test, not loaded as a profile: the rest of the suite keeps Hypothesis' defaults.
REPRODUCIBLE = settings(
    derandomize=True, database=None, deadline=None, max_examples=200, suppress_health_check=[HealthCheck.too_slow]
)
D, L, U = Risk.DESTRUCTIVE, Risk.LOCK_HAZARD, Risk.UNKNOWN
Draw = Callable[[st.SearchStrategy[Any]], Any]

# --- arbitrary text ----------------------------------------------------------------------

CHARACTERS = st.sampled_from("'\"$;()/*-\\\n\r\t .,&_eEuUabxBNXä1\u00a0\u0131😀") | st.characters(
    exclude_categories=["Cs"]
)
PIECES = ("'", '"', "''", "$$", "$t$", "/*", "*/", "--", "\n", "\r", " ", ";", "(", ")", "\\", "E'", "U&'", 'U&"', ".")
ARBITRARY = st.text(CHARACTERS, max_size=60) | st.lists(
    st.sampled_from((*PIECES, "a", "CREATE ", "FUNCTION ", "BEGIN ", "ATOMIC ", "END")), max_size=25
).map("".join)

# Keywords and punctuation in any order, to reach every branch of the classifier with truncated and odd statements.
SOUP = (
    "CREATE ALTER DROP TABLE FOREIGN INDEX VIEW MATERIALIZED TYPE ONLY IF NOT EXISTS OR REPLACE TEMP UNIQUE ON ALL IN "
    "AS WITH DELETE FROM SELECT UPDATE MERGE COPY PROGRAM REINDEX REFRESH VACUUM FULL CONCURRENTLY ADD CONSTRAINT "
    "CHECK PRIMARY KEY USING VALID COLUMN SET DATA NULL TABLESPACE ATTACH DETACH PARTITION INHERIT RENAME TO SCHEMA "
    "STORED FUNCTION PROCEDURE BEGIN ATOMIC END CASE UESCAPE TRUE off a t ( ) ( ) , . * = ; 1 'on' \"a\""
).split()
HEADS = ("CREATE", "CREATE TABLE", "CREATE INDEX", "ALTER", "ALTER TABLE", "ALTER TABLE t", "ALTER TABLE ONLY (")
HEADS += ("DROP", "COPY (", "COPY", "MERGE", "REINDEX (", "REFRESH", "VACUUM", "")


def soup(words: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    return st.tuples(st.sampled_from(HEADS), st.lists(words, max_size=14).map(" ".join)).map(" ".join)


# --- well-formed SQL ---------------------------------------------------------------------

# Whitespace and comments that may stand between two tokens; each starts with a space, so no token grows into it.
TRIVIA = st.lists(
    st.sampled_from(
        [" ", "\t", "\n", "\r\n", "\r", "\f", "\v", "/**/", "/* ; DROP TABLE t */", "/* a /* ; */ ' */"]
        + ["-- ' ; $$\n", "-- ( /*\r"]
    ),
    min_size=1,
    max_size=3,
).map(lambda parts: " " + "".join(parts))


def spaced(draw: Draw, lexemes: Sequence[str]) -> str:
    """The lexemes with drawn trivia around them; a space only between two quotes, which a newline would join."""
    sql, previous = "", ""
    for lexeme in lexemes:
        sql += (" " if previous.endswith("'") and lexeme.startswith("'") else draw(TRIVIA)) + lexeme
        previous = lexeme
    return sql + draw(TRIVIA)


def recased(draw: Draw, lexeme: str) -> str:
    """The lexeme with drawn ASCII letters in the other case; one holding a quote or `$` is left as it is."""
    if any(mark in lexeme for mark in "'\"$"):
        return lexeme
    flips = draw(st.integers(0, 2 ** len(lexeme) - 1))
    return "".join(c.swapcase() if c.isascii() and flips >> i & 1 else c for i, c in enumerate(lexeme))


Atom = tuple[str, Kind, str]  # the source text, and the kind and text of the one token it is


def same(kind: Kind, *sources: str) -> list[Atom]:
    """Atoms whose token text is the source itself."""
    return [(source, kind, source) for source in sources]


ATOMS = [
    *same(Kind.WORD, "select", "from", "table", "drop", "delete", "case", "end", "begin", "atomic", "function"),
    *same(Kind.WORD, "create", "as", "a", "t", "_y", "a$b", "e", "U", "ä", "таблица", "x😀$a$", "\u00a0nbsp"),
    *same(Kind.STRING, "'a;b'", "'it''s;'", "'\\'", "'(--'", "'/*'", "E'\\';'", "e'\\\\'", "B'10'", "X'ff'", "N';'"),
    *same(Kind.STRING, "U&';'", "$$;$$", "$tag$ $$ ; ) $tag$", "$ä$ ' $ä$", "E'a'\n'\\';'", "'a' -- ;\n';'"),
    *same(Kind.QUOTED, 'U&"d\\0061t;"'),
    *((f'"{name.replace(chr(34), chr(34) * 2)}"', Kind.QUOTED, name) for name in ("a;b", 'a"b', "--", "/*", "ü (")),
    *same(Kind.OTHER, "=", "+", "-", "*", "/", "<", ".", "1", "$", ":", "["),
    *same(Kind.PUNCT, ","),
]
# An atom (a tuple) or a parenthesised group (a list) of them, in which a `;` splits nothing.
NODES = st.recursive(
    st.sampled_from(ATOMS),
    lambda children: st.lists(children | st.sampled_from(same(Kind.PUNCT, ";")), max_size=4),
    max_leaves=8,
)
# No start opens a `BEGIN ATOMIC` body, whatever words follow it.
STARTS = ("SELECT", "INSERT INTO", "UPDATE", "DELETE FROM", "CREATE TABLE", "CREATE VIEW function", "BEGIN", "END")


def flatten(node: Any, depth: int = 0) -> Iterator[tuple[Atom, int]]:
    """The atoms of a node in order, each with the number of parentheses open before it."""
    if isinstance(node, tuple):
        yield node, depth
        return
    yield ("(", Kind.PUNCT, "("), depth
    for child in node:
        yield from flatten(child, depth + 1)
    yield (")", Kind.PUNCT, ")"), depth


@st.composite
def statements(draw: Draw) -> tuple[str, list[tuple[Kind, str, int]]]:
    """One well-formed statement without its `;`, and the tokens it is made of."""
    start = same(Kind.WORD, *draw(st.sampled_from(STARTS)).split())
    atoms = [pair for node in [*start, *draw(st.lists(NODES, max_size=8))] for pair in flatten(node)]
    sql = spaced(draw, [atom[0] for atom, _ in atoms])
    return sql, [(kind, text, depth) for (_, kind, text), depth in atoms]


SEMICOLONS = st.lists(st.sampled_from([";", " ;", "/* ; */;", "-- ;\n;", "\n;\r\n"]), min_size=1, max_size=3).map(
    "".join
)

# --- the splitter ------------------------------------------------------------------------


@REPRODUCIBLE
@given(ARBITRARY)
def test_split_reads_any_text(sql: str) -> None:
    for statement in _sql.split(sql):
        assert statement.tokens or statement.broken
        assert all(token.kind is not Kind.BROKEN and token.depth >= 0 for token in statement.tokens)


@REPRODUCIBLE
@given(st.data(), st.lists(statements(), max_size=4), st.booleans(), st.booleans())
def test_joined_statements_split_into_each_one(
    data: st.DataObject, generated: list[tuple[str, list[tuple[Kind, str, int]]]], leading: bool, trailing: bool
) -> None:
    script = data.draw(SEMICOLONS) if leading else ""
    for i, (sql, _) in enumerate(generated):
        script += (data.draw(SEMICOLONS) if i else "") + sql
    script += data.draw(SEMICOLONS) if trailing else ""
    result = _sql.split(script)
    assert [([(t.kind, t.text, t.depth) for t in s.tokens], s.broken) for s in result] == [
        (tokens, None) for _, tokens in generated
    ]
    assert result == [statement for sql, _ in generated for statement in _sql.split(sql)]


LABELS = ("case", "end", "atomic", "begin", "delete", "function", "a")
EXPRESSIONS = (
    "1",
    "'END;'",
    "$$;END$$",
    "r . case",
    "r . end",
    '"end"',
    "( SELECT 1 end )",
    "CASE WHEN true THEN 1 END",
    "CASE x WHEN 1 THEN CASE WHEN true THEN 2 END ELSE 3 END",
    "CASE WHEN true THEN ( SELECT 1 AS case ) END",
)
COLUMN = st.tuples(
    st.sampled_from(EXPRESSIONS),
    st.just("") | st.tuples(st.sampled_from(["AS ", ""]), st.sampled_from(LABELS)).map("".join),
).map(" ".join)
BODY_STATEMENT = st.lists(COLUMN, min_size=1, max_size=3).map(lambda columns: "SELECT " + " , ".join(columns))
ROUTINES = ("FUNCTION f ( ) RETURNS int LANGUAGE sql", "PROCEDURE p ( )")


@st.composite
def atomic_routines(draw: Draw) -> tuple[str, int]:
    """A routine with a `BEGIN ATOMIC` body and a `DROP TABLE` after it, and the routine's number of tokens."""
    create = draw(st.sampled_from(["CREATE", "CREATE OR REPLACE"]))
    body = "".join(f"{statement} ; " for statement in draw(st.lists(BODY_STATEMENT, max_size=4)))
    routine = f"{create} {draw(st.sampled_from(ROUTINES))} BEGIN ATOMIC {body}END".split()
    lexemes = [*routine, ";", "DROP", "TABLE", "victim"]
    return spaced(draw, [recased(draw, lexeme) for lexeme in lexemes]), len(routine)


@REPRODUCIBLE
@given(atomic_routines())
def test_a_begin_atomic_body_ends_at_its_own_end(routine: tuple[str, int]) -> None:
    sql, length = routine
    split = _sql.split(sql)
    assert [len(statement.tokens) for statement in split] == [length, 3]
    assert [token.keyword for token in split[1].tokens] == ["DROP", "TABLE", "VICTIM"]
    assert [(f.statement, f.reason) for f in classify(sql).findings] == [(2, "DROP TABLE")]


# --- the classifier ----------------------------------------------------------------------

Findings = tuple[tuple[Risk, str], ...]
INDEX_HAZARD = (L, "CREATE INDEX without CONCURRENTLY")
# Statements as space-separated lexemes with their findings. None creates a table another one alters or indexes, so
# each keeps its findings wherever it stands.
HARMLESS: dict[str, Findings] = {
    "INSERT INTO t VALUES ( 1 , 'DROP;' )": (),
    "UPDATE t SET a = 'x;DELETE'": (),
    "SET search_path TO s": (),
    "ALTER TABLE t RENAME TO u": (),
    "ALTER TABLE t ADD COLUMN c int": (),
    "CREATE INDEX CONCURRENTLY i ON t ( a )": (),
    "CREATE TABLE fresh ( a int )": (),
    "CREATE TABLE IF NOT EXISTS victim ( a int )": (),
    "CREATE TABLE s . victim ( a int )": (),
    'CREATE TABLE "Victim" ( a int )': (),
    "CREATE FUNCTION f ( ) RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1 AS case ; END": (),
    "CREATE INDEX i ON t ( a )": (INDEX_HAZARD,),
    "ALTER TABLE t ALTER COLUMN a TYPE bigint": ((L, "ALTER COLUMN TYPE"),),
    "ALTER TABLE t ADD CHECK ( a > 0 ) , ADD u int UNIQUE": (
        (L, "ADD CONSTRAINT without NOT VALID"),
        (L, "ADD COLUMN with UNIQUE"),
    ),
    "REINDEX TABLE t": ((L, "REINDEX without CONCURRENTLY"),),
    "VACUUM FULL t": ((L, "VACUUM FULL"),),
    "SELECT 1": ((U, "SELECT"),),
    "DO $$drop;table$$": ((U, "DO block"),),
    "BEGIN": ((U, "transaction control"),),
    "FROBNICATE t": ((U, "unrecognised statement"),),
}
ALTERATIONS: dict[str, Findings] = {
    "ALTER TABLE victim DROP COLUMN a": ((D, "ALTER TABLE DROP COLUMN"),),
    "ALTER TABLE ONLY ( victim ) DROP a": ((D, "ALTER TABLE DROP COLUMN"),),
    "ALTER TABLE victim DROP CONSTRAINT c , ALTER a SET NOT NULL": (
        (D, "ALTER TABLE DROP CONSTRAINT"),
        (L, "SET NOT NULL"),
    ),
}
# Destructive even on a table the same SQL created.
ALWAYS: dict[str, Findings] = {
    "DROP TABLE victim": ((D, "DROP TABLE"),),
    "TRUNCATE victim": ((D, "TRUNCATE"),),
    "DELETE FROM victim": ((D, "DELETE"),),
    "MERGE INTO victim USING s ON true WHEN MATCHED THEN DELETE": ((D, "MERGE with DELETE"),),
    "COPY ( DELETE FROM victim RETURNING a ) TO STDOUT": ((D, "COPY with DELETE"),),
    "CREATE TABLE kept AS WITH d AS ( DELETE FROM victim RETURNING * ) SELECT * FROM d": (
        (D, "CREATE TABLE AS with DELETE"),
    ),
    "CREATE TABLE kept AS WITH m AS ( MERGE INTO victim USING s ON true WHEN MATCHED THEN DELETE RETURNING s.a ) "
    "SELECT * FROM m": ((D, "CREATE TABLE AS with DELETE"),),
}
POOL = HARMLESS | ALTERATIONS | ALWAYS
SEVERITY = (Risk.SAFE, U, L, D)


@REPRODUCIBLE
@given(ARBITRARY | soup(st.sampled_from(SOUP)))
def test_classify_reads_any_text(sql: str) -> None:
    result = classify(sql)
    numbers = [finding.statement for finding in result.findings]
    assert numbers == sorted(numbers)
    assert all(1 <= number <= max(1, len(_sql.split(sql))) for number in numbers)
    assert all(finding.risk is not Risk.SAFE and finding.reason for finding in result.findings)
    assert result.risk is max((f.risk for f in result.findings), key=SEVERITY.index, default=Risk.SAFE)


@REPRODUCIBLE
@given(st.data(), st.lists(st.sampled_from(list(POOL)), min_size=1, max_size=5))
def test_each_statement_keeps_its_findings_under_any_trivia_and_case(data: st.DataObject, chosen: list[str]) -> None:
    lexemes = [lexeme for statement in chosen for lexeme in (*statement.split(" "), ";")]
    sql = spaced(data.draw, [recased(data.draw, lexeme) for lexeme in lexemes])
    result = classify(sql)
    expected = [(risk, number, reason) for number, text in enumerate(chosen, 1) for risk, reason in POOL[text]]
    assert [(f.risk, f.statement, f.reason) for f in result.findings] == expected
    assert result.risk is max((risk for risk, _, _ in expected), key=SEVERITY.index, default=Risk.SAFE)


# After `CREATED`, `victim` is a new table; after each of `NOT_NEW`, which only look like that, it is an old one.
CREATED = ["CREATE TABLE victim ( a int )"]
NOT_NEW = [
    ["CREATE TABLE IF NOT EXISTS victim ( a int )"],
    ["CREATE TABLE s . victim ( a int )"],
    ['CREATE TABLE "Victim" ( a int )'],
    [*CREATED, "SET search_path TO s"],
    [*CREATED, "ALTER TABLE big RENAME TO victim"],
]
OTHERS = st.lists(st.sampled_from(list(HARMLESS)) | statements().map(lambda generated: generated[0]), max_size=2)


@REPRODUCIBLE
@given(st.data(), st.sampled_from(list(ALTERATIONS | ALWAYS)))
def test_a_destructive_statement_is_reported_among_any_others(data: st.DataObject, destructive: str) -> None:
    # a table the SQL created may be altered without a finding, never dropped or emptied
    creation = CREATED if destructive in ALWAYS else data.draw(st.sampled_from(NOT_NEW))
    before = [*data.draw(OTHERS), *creation, *data.draw(OTHERS)]
    sql = ";".join([*before, destructive, *data.draw(OTHERS)])
    found = {(f.risk, f.statement, f.reason) for f in classify(sql).findings}
    assert {(risk, len(before) + 1, reason) for risk, reason in POOL[destructive]} <= found


MARKER = "zqxv"
MARKED = ("zqxv", '"zqxv"', "'zqxv'", "$$zqxv$$", "$zqxv$;$zqxv$", "s . zqxv", "/* zqxv */", "-- zqxv\n")
MARKED += ("E'zqxv'", 'U&"zqxv"', "\\zqxv", "'zqxv")


@REPRODUCIBLE
@given(soup(st.sampled_from(SOUP) | st.sampled_from(MARKED)))
def test_a_reason_never_holds_a_name_or_a_literal(sql: str) -> None:
    assert not [finding.reason for finding in classify(sql).findings if MARKER in finding.reason.lower()]


# --- the checksum ------------------------------------------------------------------------

ASCII_SPACE = " \t\n\r\f\v"  # stated here, not imported: what the checksum trims
# Characters `str.strip` removes and PostgreSQL reads as part of a name, and the byte-order mark.
OTHER_SPACE = "\x1c\x1d\x1e\x1f\x85\u00a0\u1680\u2003\u2028\u2029\u3000\ufeff"
TEXT = st.text(st.sampled_from(ASCII_SPACE + OTHER_SPACE + "ab;'é") | st.characters(exclude_categories=["Cs"]))
# a step refuses blank SQL, so one character of it is never whitespace
SQL = st.tuples(TEXT, st.sampled_from("ax;'é"), TEXT).map("".join)
CHARACTER = st.characters(exclude_categories=["Cs"], exclude_characters="\r\n")
LINE = st.text(CHARACTER, max_size=8)
OUTER = st.text(st.sampled_from(ASCII_SPACE), max_size=5)


def checksum(sql: str) -> str:
    return Step("x", sql).checksum


@REPRODUCIBLE
@given(SQL)
def test_the_checksum_is_the_sha256_of_the_normalised_utf8(sql: str) -> None:
    lines = "\n".join(re.split("\r\n|\r|\n", sql))
    trimmed = re.sub(r"\A[ \t\n\r\f\v]+|[ \t\n\r\f\v]+\Z", "", lines)
    assert checksum(sql) == hashlib.sha256(trimmed.encode("utf-8")).hexdigest()


@REPRODUCIBLE
@given(st.lists(LINE, max_size=5), st.sampled_from(["\n", "\r\n", "\r"]), OUTER, OUTER)
def test_the_checksum_ignores_newline_style_and_outer_ascii_whitespace(
    lines: list[str], newline: str, before: str, after: str
) -> None:
    body = ["x", *lines, "y"]
    assert checksum(before + newline.join(body) + after) == checksum("\n".join(body))


@REPRODUCIBLE
@given(TEXT, st.lists(CHARACTER, min_size=2, max_size=2, unique=True), TEXT)
def test_the_checksum_sees_every_interior_character(head: str, pair: list[str], tail: str) -> None:
    one, other = (checksum(f"x{head}{character}{tail}y") for character in pair)
    assert one != other
    assert checksum(f"x{head}{tail}y") != one


@REPRODUCIBLE
@given(st.sampled_from(OTHER_SPACE), SQL)
def test_the_checksum_keeps_outer_non_ascii_whitespace(character: str, sql: str) -> None:
    assert checksum(character + sql) != checksum(sql)
    assert checksum(sql + character) != checksum(sql)
