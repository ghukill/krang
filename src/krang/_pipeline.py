"""CLI query plan: read one input relation, expand krang(), consume typed rows."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from ._model import Node
from ._output import staged_file

if TYPE_CHECKING:
    import duckdb


def node_query(
    db: duckdb.DuckDBPyConnection, source: Path | None, sql: str | None, fmt: str
) -> tuple[str, list]:
    """Keep paths and values out of SQL. Only --sql is executable input."""
    if sql is not None:
        import duckdb

        statements = db.extract_statements(sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise ValueError("--sql expects one SELECT returning a document column")
        if source is not None:
            db.execute("ATTACH ? AS src (READ_ONLY)", [str(source)])
        db.execute("CREATE TEMP VIEW krang_input AS " + sql)
        columns = {name.lower() for name in db.table("krang_input").columns}
        if "document" not in columns:
            raise ValueError("--sql requires a column named document")
        key = "document_id" if "document_id" in columns else "row_number() OVER ()"
        return (
            (
                f"SELECT {key} AS document_id, "
                "unnest(krang(document, ?), recursive := true) FROM krang_input"
            ),
            [fmt],
        )
    if source is None:
        return "FROM krang_rows(?, ?)", [sys.stdin.buffer.read(), fmt]
    # A file is a single value, not a glob of unrelated documents. Reading a
    # BLOB lets Expat and the JSON decoder honor the original byte encoding.
    return (
        (
            "SELECT unnest(krang(coalesce((SELECT content FROM read_blob(?)), "
            "error('input file not found')), ?), recursive := true)"
        ),
        [str(source), fmt],
    )


@contextmanager
def destination(target: Path | None, writer: str) -> Generator[Path | None, None, None]:
    """Close the DuckDB connection before publishing a staged file."""
    if target is not None:
        with staged_file(target, replace=writer != "duckdb") as staged:
            yield staged
    elif writer in ("jsonl", "tree"):
        yield None
    else:
        # COPY needs a seekable destination for Parquet. Don't emit a partial
        # export on stdout if a later record fails.
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "nodes"
            yield path
            with path.open("rb") as src:
                copyfileobj(src, sys.stdout.buffer)


def _delimited(query: str) -> str:
    # Match write_csv/write_tsv: disambiguate literal backslashes from NULL
    # and emit namespace maps as JSON, not DuckDB's MAP display syntax.
    escaped = [
        f"CASE WHEN starts_with({col}, '\\') THEN '\\' || {col} ELSE {col} END AS {col}"
        for col in ("name", "value", "namespace", "prefix")
    ]
    escaped.append("to_json(namespace_declarations) AS namespace_declarations")
    return f"SELECT * REPLACE ({', '.join(escaped)}) FROM ({query})"


def _lines(
    db: duckdb.DuckDBPyConnection, tree: Callable[[Node], str] | None
) -> Iterator[str]:
    # Restore the JSON types used by the v1 text displays. COPY ... FORMAT JSON
    # would quote numbers as strings or normalize their original tokens.
    columns = [col[0] for col in db.description]
    while batch := db.fetchmany(2048):
        for row in batch:
            fields = dict(zip(columns, row))
            doc_id = (
                json.dumps(fields.pop("document_id"), default=str)
                if "document_id" in fields
                else None
            )
            for key in ("name", "value"):
                if fields[key] is not None:
                    fields[key] = fields[key].decode("utf-8", "surrogatepass")
            if fields["kind"] == "boolean":
                fields["value"] = fields["value"] == "true"
            node = Node(**fields)
            if tree:
                line = tree(node)
                if node.depth == 0 and doc_id is not None:
                    line += f" [{doc_id}]"
                yield line
            else:
                line = node.to_json()
                if doc_id is not None:
                    line = '{"document_id":' + doc_id + "," + line[1:]
                yield line


def export(
    db: duckdb.DuckDBPyConnection,
    query: str,
    params: list,
    writer: str,
    path: Path | None,
    tree: Callable[[Node], str],
) -> None:
    if writer == "duckdb":
        db.execute("CREATE TABLE nodes AS " + query, params)
    elif writer in ("jsonl", "tree"):
        db.execute(query, params)
        sink = (
            path.open("w", encoding="utf-8", newline="")
            if path
            else nullcontext(sys.stdout)
        )
        with sink as stream:
            for line in _lines(db, tree if writer == "tree" else None):
                print(line, file=stream)
    else:
        assert path is not None
        if writer == "parquet":
            options = "FORMAT PARQUET, COMPRESSION ZSTD, PARQUET_VERSION V2"
        else:
            query = _delimited(query)
            delimiter = "," if writer == "csv" else "\t"
            options = f"FORMAT CSV, HEADER, DELIMITER '{delimiter}', NULL '\\N', NEW_LINE '\\r\\n'"
        db.execute(f"COPY ({query}) TO ? ({options})", [*params, str(path)])
