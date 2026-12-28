"""Console output: the only module of the package that prints or reads.

Input: messages and tabular or JSON-able values from the CLI, and the answer to a confirmation from stdin. Output:
lines on stdout (results, success and information) or stderr (warnings, errors and the confirmation question), so
output can be piped. A stream that is closed, or whose reader is gone, swallows what is written to it; a stream that
fails for another reason is lost too, and only on stdout does the failure reach the caller. Icon vocabulary: ✅ success,
ℹ️ information, ⚠️ warning, ❌ error; the text never repeats the level the icon shows.
Conventions: `.claude/skills/caverns-of-time-development/references/style.md#messages`.
"""

from __future__ import annotations

import io
import json
import os
import sys
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TextIO
from weakref import WeakSet

__all__ = [
    "JSON_SCHEMA_VERSION",
    "confirm",
    "emit_json",
    "error",
    "guarded_output",
    "info",
    "interactive",
    "success",
    "table",
    "text",
    "warning",
]

# The layout of every JSON document `chromie` prints: an added key keeps it, any other change bumps it.
JSON_SCHEMA_VERSION = 1
_GAP = "  "
_NONE_CELL = "-"
_lost: WeakSet[TextIO] = WeakSet()  # streams that failed a write
_escaping: WeakSet[TextIO] = WeakSet()  # streams whose error handler `guarded_output` switched to escaping


def _present(stream: TextIO | None) -> TextIO | None:
    """*stream*, or None when there is none (the shell closed it, `>&-` or `<&-`) or it is closed."""
    return None if getattr(stream, "closed", False) else stream


def _write(stream: TextIO | None, value: str, *, flush: bool = False) -> bool:
    """Write *value* to *stream*; False when nobody can read it (no stream, a closed or a lost one).

    A stream that fails is lost: its file descriptor, when it has one, is pointed at the null device (the `signal`
    module's "Note on SIGPIPE"), so that the flush at shutdown is silent. The failure is raised only for stdout and
    only when it is not a reader that is gone (`ConnectionError`).
    """
    stream = _present(stream)
    if stream is None or stream in _lost:
        return False
    try:
        stream.write(value)
        if flush and hasattr(stream, "flush"):
            stream.flush()
    except OSError as exc:
        _lose(stream)
        if stream is sys.stdout and not isinstance(exc, ConnectionError):
            raise
        return False
    return True


def _lose(stream: TextIO) -> None:
    _lost.add(stream)
    try:
        descriptor = stream.fileno()
    except (AttributeError, OSError):  # a caller's or an in-memory stream (`UnsupportedOperation` is an `OSError`)
        return
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, descriptor)
    if null != descriptor:  # equal when the caller had closed it: `os.open` reused the number
        os.close(null)


def _line(stream: TextIO | None, message: str) -> None:
    _write(stream, f"{message}\n")


@contextmanager
def guarded_output() -> Iterator[None]:
    """Keep output from deciding a command's outcome while the block runs; flush on the way out.

    A closed stdout or stderr object is set aside as `None`, so that argparse treats it as absent too. A stdout that
    would refuse a character its encoding lacks (an icon, say) writes it as a backslash escape, as stderr does; an
    error handler the user chose is kept. The flush meets a failing stream here and not at shutdown. Streams and
    handler are restored afterwards, also after `SystemExit`; a lost stream is not restored: its descriptor stays on
    the null device for the rest of the process. `OSError` when stdout cannot be written.
    """
    closed = {name: getattr(sys, name) for name in ("stdout", "stderr")}
    closed = {name: stream for name, stream in closed.items() if getattr(stream, "closed", False)}
    switched: tuple[io.TextIOWrapper, str] | None = None  # stdout and the handler it had
    try:
        for name in closed:
            setattr(sys, name, None)
        stdout = sys.stdout
        if isinstance(stdout, io.TextIOWrapper) and stdout.errors in ("strict", "surrogateescape"):
            # `reconfigure` flushes: the caller's pending text goes through `_write` first, which meets a dead pipe.
            if _write(stdout, "", flush=True):
                switched = stdout, stdout.errors  # surrogateescape is the C locale's default
                stdout.reconfigure(errors="backslashreplace")
                _escaping.add(stdout)
        yield
    finally:
        try:
            for stream in (sys.stderr, sys.stdout):  # stdout last: its failure is raised
                _write(stream, "", flush=True)
        finally:
            for name, stream in closed.items():
                setattr(sys, name, stream)
            if switched:
                _escaping.discard(switched[0])
                try:
                    switched[0].reconfigure(errors=switched[1])
                except OSError:  # a lost stream whose object still fails (no descriptor to point elsewhere)
                    if switched[0] not in _lost:
                        raise


def success(message: str) -> None:
    """Print a success line on stdout."""
    _line(sys.stdout, f"✅ {message}")


def text(value: str) -> None:
    """Print *value* on stdout as it is, without an icon, ending in exactly one newline (added when it lacks one).

    The value is data, so `guarded_output` does not escape it: `UnicodeEncodeError`, with nothing written, when
    stdout's encoding cannot hold it. An error handler the user chose applies as usual.
    """
    written = value if value.endswith("\n") else f"{value}\n"
    if sys.stdout in _escaping:  # it was strict before the switch
        written.encode(sys.stdout.encoding)
    _write(sys.stdout, written)


def info(message: str) -> None:
    """Print an information line on stdout."""
    _line(sys.stdout, f"ℹ️ {message}")


def warning(message: str) -> None:
    """Print a warning line on stderr."""
    _line(sys.stderr, f"⚠️ {message}")


def error(message: str) -> None:
    """Print an error line on stderr."""
    _line(sys.stderr, f"❌ {message}")


def interactive() -> bool:
    """Whether stdin is a terminal, so a person can be asked; False without a stdin."""
    stdin = _present(sys.stdin)
    return stdin is not None and stdin.isatty()


def confirm(question: str) -> bool:
    """Ask *question* on stderr and read one line from stdin; true only for `y` or `yes` (any case), else false.

    No stdin, end of input (no line), Ctrl-C and a question nobody can see (stderr closed) are refusals.
    """
    stdin = _present(sys.stdin)
    if stdin is None or not _write(sys.stderr, f"{question} [y/N] ", flush=True):
        return False
    try:
        answer = stdin.readline()
    except KeyboardInterrupt:
        _line(sys.stderr, "")  # the answer's line was never ended
        return False
    return answer.strip().lower() in ("y", "yes")


def table(headers: Sequence[str] | None, rows: Sequence[Sequence[object]], *, right: Collection[int] = ()) -> None:
    """Print a table on stdout: columns padded to the widest cell, `None` shown as `-`.

    Without `headers` (None) no header line is printed and the widths come from the rows alone. Columns whose
    index is in `right` are right-aligned; trailing whitespace is stripped from each line.
    """
    cells = [[str(h) for h in headers]] if headers is not None else []
    cells += [[_NONE_CELL if value is None else str(value) for value in row] for row in rows]
    widths = [max(len(line[i]) for line in cells) for i in range(len(cells[0]) if cells else 0)]
    for line in cells:
        padded = [text.rjust(widths[i]) if i in right else text.ljust(widths[i]) for i, text in enumerate(line)]
        _line(sys.stdout, _GAP.join(padded).rstrip())


def emit_json(document: Mapping[str, object]) -> None:
    """Print `document` as indented JSON on stdout, `schema_version` first; values JSON cannot encode become text."""
    _line(sys.stdout, json.dumps({"schema_version": JSON_SCHEMA_VERSION, **document}, indent=2, default=str))
