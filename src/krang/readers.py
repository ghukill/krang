"""Frame source records before the single-document parser sees their payloads."""

from __future__ import annotations

import glob
import json
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from io import BytesIO, TextIOWrapper
from os import PathLike
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, get_args

import duckdb

from .model import Format
from .parse import Input, _chunks, read_stream
from .parse_csv import read_rows

Source = Input | PathLike[str]
InputFormat = Literal[Format, "jsonl", "ndjson", "parquet"]
_SUFFIXES: dict[str, InputFormat] = {fmt: fmt for fmt in get_args(InputFormat)}
_SUFFIXES.update(htm="html", yml="yaml")


@dataclass(frozen=True, slots=True)
class DocumentQuery:
    """A document per result row, or an envelope with a remaining selector."""

    sql: str
    params: list
    selector: str | None = None


def file_format(source: Source | None) -> InputFormat | None:
    if isinstance(source, PathLike):
        return _SUFFIXES.get(Path(source).suffix[1:].lower())
    return None


@contextmanager
def _input_path(source: Source) -> Generator[Path, None, None]:
    """Give a file reader a path without collecting a stream into one BLOB."""
    if isinstance(source, PathLike):
        yield Path(source)
        return
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "input"
        with path.open("wb") as out:
            for chunk in _chunks(source):
                out.write(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
        yield path


def _array_encoding(source: Path | str | bytes) -> str | None:
    """Look only as far as the first token. Never split a root object."""
    if isinstance(source, str):
        return "utf-8" if source.lstrip("\ufeff \r\n\t").startswith("[") else None
    with BytesIO(source) if isinstance(source, bytes) else source.open("rb") as stream:
        encoding = json.detect_encoding(stream.read(4))
        stream.seek(0)
        # This could still be XML with a non-UTF encoding. The actual document
        # reader, not this probe, is responsible for validating the bytes.
        with TextIOWrapper(stream, encoding=encoding, errors="replace") as text:
            while chunk := text.read(8192):
                if head := chunk.lstrip(" \r\n\t"):
                    return encoding if head.startswith("[") else None
    return None


@contextmanager
def _json_records(
    source: Source, encoding: str | None, *, require_match: bool = False
) -> Generator[DocumentQuery, None, None]:
    # Raw records, not inferred columns: keep duplicate keys and number tokens.
    reader = (
        "read_json_objects(?, format='array', hive_partitioning=false)"
        if encoding
        else "read_ndjson_objects(?, hive_partitioning=false)"
    )
    records = f"{reader} WITH ORDINALITY"
    document = "json::VARCHAR"
    if require_match:
        # An explicit JSONPath with no matches is an error. The one-row join
        # supplies a sentinel only for []; JSON null itself is the text 'null'.
        records += " RIGHT JOIN (SELECT 1) ON true"
        document = "coalesce(json::VARCHAR, error('no documents matched $[*]'))"
    query = f"""
        SELECT ordinality AS document_id, {document} AS document, 'json' AS fmt
        FROM {records}
    """
    if encoding and encoding not in ("utf-8", "utf-8-sig"):
        # DuckDB's JSON scanner is UTF-8 only; Python also accepts UTF-16/32.
        with (
            _input_path(source) as original,
            original.open(encoding=encoding) as text,
            _input_path(text) as path,
        ):
            yield DocumentQuery(query, [glob.escape(str(path))])
    else:
        with _input_path(source) as path:
            yield DocumentQuery(query, [glob.escape(str(path))])


def _column(names: list[str], name: str) -> int:
    if name not in names:
        raise ValueError(f"no such column: {name!r}")
    if names.count(name) != 1:
        raise ValueError(f"ambiguous column: {name!r}")
    return names.index(name)


def _parquet(
    db: duckdb.DuckDBPyConnection,
    path: Path,
    fmt: str,
    column: str | None,
    document_id_column: str | None,
) -> DocumentQuery:
    # Bound filenames are still globs. Identifiers must be checked against the
    # actual file, then quoted as a single name (including dots and quotes).
    filename = glob.escape(str(path))
    reader = "read_parquet(?, hive_partitioning=false)"
    schema = db.execute(f"DESCRIBE FROM {reader}", [filename]).fetchall()
    names = [name for name, *_ in schema]

    def quoted(name: str) -> str:
        _column(names, name)
        return '"' + name.replace('"', '""') + '"'

    # A column named like the table alias would shadow the whole-row struct.
    alias = "_krang_record"
    lowered = {name.lower() for name in names}
    while alias in lowered:
        alias += "_"
    if column is None and fmt != "auto":
        if len(names) != 1:
            raise ValueError("specify --column to choose a Parquet document column")
        column = names[0]
    if column is None:
        document = f"to_json({alias})::VARCHAR"
        fmt = "json"
    else:
        payload = quoted(column)
        if schema[names.index(column)][1] not in ("VARCHAR", "BLOB", "JSON"):
            raise ValueError("--column requires a text or binary document column")
        document = f"coalesce({payload}, error('NULL document in Parquet column'))"
    key = ""
    if document_id_column is not None:
        key = f"{quoted(document_id_column)}::VARCHAR AS source_document_id,"
    query = f"""
        SELECT row_number() OVER () AS document_id, {key} {document} AS document, ? AS fmt
        FROM {reader} AS {alias}
    """
    return DocumentQuery(query, [fmt, filename])


@contextmanager
def _delimited(
    db: duckdb.DuckDBPyConnection,
    path: Path,
    delimiter: str,
    header: bool,
    fmt: str,
    column: str | None,
    document_id_column: str | None,
) -> Generator[DocumentQuery, None, None]:
    # DuckDB's CSV column inference renames duplicate/empty headers and loses
    # empty strings and ragged rows. Buffer literal logical rows, not the file.
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = read_rows(stream, delimiter)
        names = next(rows, []) if header else None
        if names is None and (column is not None or document_id_column is not None):
            raise ValueError("column selection requires a header")
        key = ""
        if document_id_column is not None:
            index = _column(names or [], document_id_column) + 1
            key = f"cells[{index}] AS source_document_id,"
        if column is not None:
            index = _column(names or [], column) + 1
            document = f"coalesce(cells[{index}], error('missing document cell'))"
            params = [fmt]
        else:
            document = "{'names': ?::VARCHAR[], 'cells': cells}"
            params = [names, "csv-row"]
        db.execute("CREATE TEMP TABLE krang_input(cells VARCHAR[])")
        with db.appender("krang_input") as appender:
            appender.append_rows((row,) for row in rows)
    query = f"""
        SELECT row_number() OVER () AS document_id, {key} {document} AS document, ? AS fmt
        FROM krang_input
    """
    try:
        yield DocumentQuery(query, params)
    finally:
        db.execute("DROP TABLE krang_input")


@contextmanager
def read_source(
    db: duckdb.DuckDBPyConnection,
    source: Source,
    *,
    format: InputFormat | None,
    documents: str | None,
    single_document: bool,
    header: bool,
    column: str | None,
    document_id_column: str | None,
) -> Generator[DocumentQuery, None, None]:
    """Choose file boundaries once. A selected cell is one complete document."""
    suffix = file_format(source)
    columns = column is not None or document_id_column is not None
    container = format
    if suffix == "parquet" or (columns and suffix in ("csv", "tsv")):
        container = suffix
    if single_document and (documents is not None or columns):
        raise ValueError("--single-document cannot select documents or columns")
    if columns and container not in ("parquet", "csv", "tsv"):
        raise ValueError("--column and --document-id-column require a tabular source")
    if container in ("jsonl", "ndjson"):
        if documents is not None or single_document:
            raise ValueError("JSON Lines input already defines document boundaries")
        with _json_records(source, None) as query:
            yield query
        return
    if container == "parquet" or (container in ("csv", "tsv") and not single_document):
        if documents is not None or single_document:
            raise ValueError("tabular input already defines document boundaries")
        if format in ("jsonl", "ndjson"):
            raise ValueError("a column payload must be a single document")
        fmt = "auto" if format in (None, container) else format
        with _input_path(source) as path:
            if container == "parquet":
                yield _parquet(db, path, fmt, column, document_id_column)
            else:
                if column is None and fmt != "auto":
                    raise ValueError("specify --column to choose a document column")
                with _delimited(
                    db, path, container, header, fmt, column, document_id_column
                ) as query:
                    yield query
        return

    # Only push down $[*] for a real array; on objects it selects the values.
    with ExitStack() as stack:
        if (
            format in (None, "json")
            and documents in (None, "$[*]")
            and not single_document
        ):
            if not isinstance(source, (str, bytes)):
                source = stack.enter_context(_input_path(source))
            if encoding := _array_encoding(source):
                with _json_records(
                    source, encoding, require_match=documents is not None
                ) as query:
                    yield query
                return
        fmt = format or "auto"
        if isinstance(source, PathLike):
            query = """
                SELECT coalesce((SELECT content FROM read_blob(?)),
                                error('input file not found')) AS document, ? AS fmt
            """
            yield DocumentQuery(query, [glob.escape(str(source)), fmt], documents)
        else:
            data = source if isinstance(source, (str, bytes)) else read_stream(source)
            yield DocumentQuery(
                "SELECT ? AS document, ? AS fmt", [data, fmt], documents
            )
