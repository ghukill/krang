"""One DuckDB query for the Python relation and CLI exports."""

from __future__ import annotations

import glob
import json
import sys
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from os import PathLike
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from typing import Literal

import duckdb

from . import jsonld
from .embedded import Rule
from .model import _COLUMNS, Format, Node, Step
from .model import with_paths as _with_paths
from .outline import enrichment_outline, outline
from .output import staged_file, staged_folder
from .parse import Input, _chunks, read_stream
from .parse_json import _numeric_value
from .store import Tables, projections, stage_enrichment
from .udf import register_udf

Source = Input | PathLike[str]
# JSON Lines frames multiple documents; the parser and embedded rules see JSON.
InputFormat = Literal[Format, "jsonl", "ndjson"]


def shred(
    source: Source | None = None,
    *,
    format: InputFormat | None = None,
    header: bool = True,
    preserve_whitespace: bool = False,
    sql: str | None = None,
    documents: str | None = None,
    namespaces: dict[str, str] | None = None,
    embedded: Iterable[Rule] = (),
    on_skip: Callable[[int, str], None] | None = None,
    variant_skip_attribute: str | Iterable[str] = (),
) -> duckdb.DuckDBPyRelation:
    """Shred once into a DuckDB relation backed by a private in-memory database.

    Strings and bytes are documents. Use a Path for a file. Streams stay open.
    A .jsonl or .ndjson path (or format="jsonl") gives one document per record,
    with one-based document_id. This cannot be combined with documents or sql.
    Select matches with documents, or supply a trusted SELECT via sql instead.
    CSV and TSV use the first row as member names, not data. Pass header=False
    to read every row as an array instead. Cell values are always strings.
    XML skips whitespace-only text nodes containing a newline unless
    preserve_whitespace=True. Other text is never trimmed.
    The database also holds the pathways and variants tables that nodes refer to.
    For an existing DuckDB connection, use register_udf directly.
    """
    if (
        format is None
        and sql is None
        and isinstance(source, PathLike)
        and Path(source).suffix.lower() in (".jsonl", ".ndjson")
    ):
        format = "jsonl"
    db = duckdb.connect()
    try:
        with document_query(
            db,
            source,
            format=format,
            header=header,
            preserve_whitespace=preserve_whitespace,
            sql=sql,
            documents=documents,
            namespaces=namespaces,
            embedded=embedded,
            on_skip=on_skip,
            variant_skip_attribute=variant_skip_attribute,
        ) as (query, params):
            # A lazy UDF relation would reread the source and repeat callbacks on
            # every query. The returned table relation keeps its connection alive.
            _write_layers(db, query, params)
        if sql is not None and source is not None:
            db.execute("DETACH src")
        return db.table("nodes")
    except BaseException:
        db.close()
        raise


@contextmanager
def _jsonl_path(source: Source) -> Generator[PathLike[str], None, None]:
    """Give DuckDB a filename without collecting a stream into one BLOB."""
    if isinstance(source, PathLike):
        yield source
        return
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "input.jsonl"
        with path.open("wb") as out:
            for chunk in _chunks(source):
                out.write(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
        yield path


@contextmanager
def document_query(
    db: duckdb.DuckDBPyConnection,
    source: Source | None,
    *,
    format: InputFormat | None,
    sql: str | None,
    documents: str | None,
    namespaces: dict[str, str] | None,
    embedded: Iterable[Rule],
    on_skip: Callable[[int, str], None] | None,
    variant_skip_attribute: str | Iterable[str] = (),
    preserve_whitespace: bool = False,
    header: bool = True,
    binary_text: bool = False,
) -> Generator[tuple[str, list], None, None]:
    """Configure the shredder and select its (document, fmt) inputs.

    Values are bound as parameters. Only sql is executable.
    """
    if sql is not None and documents is not None:
        raise ValueError("choose either sql or documents to define document boundaries")
    json_lines = format in ("jsonl", "ndjson")
    if json_lines and (sql is not None or documents is not None):
        raise ValueError("JSON Lines input cannot use --sql or --documents")
    register_udf(
        db,
        documents=documents,
        namespaces=namespaces,
        embedded=embedded,
        on_skip=on_skip,
        variant_skip_attribute=variant_skip_attribute,
        preserve_whitespace=preserve_whitespace,
        header=header,
        _binary_text=binary_text,
    )
    fmt = "auto" if format is None else format
    if sql is not None:
        if source is not None and not isinstance(source, PathLike):
            raise TypeError("sql accepts only a database Path as source")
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
        yield f"SELECT {key} AS document_id, document, ? AS fmt FROM krang_input", [fmt]
    elif source is None:
        raise TypeError("shred requires a source or sql")
    elif json_lines:
        # Raw records, not inferred columns: keep duplicate keys and number tokens.
        query = """
            SELECT ordinality AS document_id, json::VARCHAR AS document, 'json' AS fmt
            FROM read_ndjson_objects(?, hive_partitioning = false) WITH ORDINALITY
        """
        with _jsonl_path(source) as path:
            yield query, [glob.escape(str(path))]
    elif isinstance(source, PathLike):
        # Preserve bytes for Expat and the JSON decoder. Both file readers
        # interpret even bound filenames as globs; a Path names one literal file.
        yield (
            (
                "SELECT coalesce((SELECT content FROM read_blob(?)), "
                "error('input file not found')) AS document, ? AS fmt"
            ),
            [glob.escape(str(source)), fmt],
        )
    else:
        document = source if isinstance(source, (str, bytes)) else read_stream(source)
        yield "SELECT ? AS document, ? AS fmt", [document, fmt]


# Documents repeat each other's definitions, and an ID determines its row.
# Sorting similar variants together compresses their attribute lists.
_LAYERS = {
    "nodes": (
        "SELECT * EXCLUDE (layers), unnest(layers.nodes, recursive := true) "
        "FROM krang_shreds"
    ),
    "pathways": (
        "FROM (SELECT DISTINCT ON (pathway_id) * FROM "
        "(SELECT unnest(layers.pathways, max_depth := 2) FROM krang_shreds)) "
        "ORDER BY path, pathway_id"
    ),
    "variants": (
        "FROM (SELECT DISTINCT ON (variant_id) * FROM "
        "(SELECT unnest(layers.variants, max_depth := 2) FROM krang_shreds)) "
        "ORDER BY pathway_id, attributes"
    ),
}
_PARQUET = "FORMAT PARQUET, COMPRESSION ZSTD, PARQUET_VERSION V2"


def _write_layers(
    db: duckdb.DuckDBPyConnection, query: str, params: list, folder: Path | None = None
) -> None:
    """Shred each document once, into three tables or three Parquet files."""
    db.execute(
        "CREATE TEMP TABLE krang_shreds AS SELECT * EXCLUDE (document, fmt), "
        f"krang_layers(document, fmt) AS layers FROM ({query})",
        params,
    )
    for name, layer in _LAYERS.items():
        if folder is None:
            db.execute(f"CREATE TABLE {name} AS {layer}")
        else:
            path = str(folder / f"{name}.parquet")
            db.execute(f"COPY ({layer}) TO ? ({_PARQUET})", [path])
    db.execute("DROP TABLE krang_shreds")


@contextmanager
def destination(target: Path | None, writer: str) -> Generator[Path | None, None, None]:
    """Close the DuckDB connection before publishing a staged file or folder."""
    if target is not None and writer == "parquet-folder":
        with staged_folder(target) as staged:
            yield staged
    elif target is not None and writer == "nodes" and target.exists():
        # Existing databases must be updated transactionally, not replaced.
        yield target.resolve()
    elif target is not None:
        with staged_file(target, replace=writer not in ("duckdb", "nodes")) as staged:
            yield staged
    elif writer in ("jsonl", "jsonld", "tree", "pathways"):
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
    # Disambiguate literal backslashes from NULL and emit namespace maps
    # as JSON rather than DuckDB's MAP display syntax.
    escaped = [
        f"CASE WHEN starts_with({col}, '\\') THEN '\\' || {col} ELSE {col} END AS {col}"
        for col in ("name", "value", "namespace", "prefix")
    ]
    escaped.append("to_json(namespace_declarations) AS namespace_declarations")
    return f"SELECT * REPLACE ({', '.join(escaped)}) FROM ({query})"


def _node(fields: dict) -> Node:
    for key in ("name", "value"):
        if isinstance(fields[key], bytes):
            fields[key] = fields[key].decode("utf-8", "surrogatepass")
    if fields["kind"] == "boolean":
        fields["value"] = fields["value"] == "true"
    elif fields["number_token"] is not None:
        fields["value"] = _numeric_value(fields["number_token"])
    return Node(**fields)


def _relation_nodes(relation: duckdb.DuckDBPyRelation) -> Iterator[Node]:
    if "document_id" in relation.columns:
        raise ValueError(
            "select one document and exclude document_id before computing paths"
        )
    rows = relation.project(", ".join(_COLUMNS)).order("node_id")
    for row in rows.iter_rows():
        yield _node(dict(zip(_COLUMNS, row)))


def with_paths(
    nodes: duckdb.DuckDBPyRelation | Iterable[Node],
) -> Iterator[tuple[Node, tuple[Step, ...]]]:
    """Pair the nodes of one complete document with their structural paths."""
    if isinstance(nodes, duckdb.DuckDBPyRelation):
        nodes = _relation_nodes(nodes)
    yield from _with_paths(nodes)


def _records(db: duckdb.DuckDBPyConnection, query: str | None = None) -> Iterator[dict]:
    if query is not None:
        db.execute(query)
    columns = [col[0] for col in db.description]
    while batch := db.fetchmany(2048):
        for row in batch:
            yield dict(zip(columns, row))


def _lines(
    db: duckdb.DuckDBPyConnection, tree: Callable[[Node], str] | None
) -> Iterator[str]:
    # Restore native JSON types and original number tokens in node displays.
    for fields in _records(db):
        doc_id = (
            json.dumps(fields.pop("document_id"), default=str)
            if "document_id" in fields
            else None
        )
        node = _node(fields)
        if tree:
            line = tree(node)
            if node.depth == 0 and doc_id is not None:
                line += f" [{doc_id}]"
        else:
            line = node.to_json()
            if doc_id is not None:
                line = '{"document_id":' + doc_id + "," + line[1:]
        yield line


def _write_lines(path: Path | None, lines: Iterable[str]) -> None:
    sink = (
        path.open("w", encoding="utf-8", newline="")
        if path
        else nullcontext(sys.stdout)
    )
    with sink as stream:
        for line in lines:
            print(line, file=stream)


def _copy(
    db: duckdb.DuckDBPyConnection,
    query: str,
    params: list,
    writer: str,
    path: Path | None,
) -> None:
    assert path is not None
    if writer == "parquet":
        options = _PARQUET
    else:
        delimiter = "," if writer == "csv" else "\t"
        options = f"FORMAT CSV, HEADER, DELIMITER '{delimiter}', NULL '\\N', NEW_LINE '\\r\\n'"
    db.execute(f"COPY ({query}) TO ? ({options})", [*params, str(path)])


def export_enrichment(
    db: duckdb.DuckDBPyConnection,
    tables: Tables,
    kind: str,
    skips: list[str],
    writer: str,
    path: Path | None,
) -> None:
    """Export every applicable occurrence, regardless of durable coverage."""
    stage_enrichment(db, tables, kind, skips)
    definitions, links = projections(kind)
    definitions = f"SELECT DISTINCT * FROM ({definitions})"
    if writer in ("duckdb", "parquet-folder"):
        assert path is not None
        names = tables.roles(kind)[-2:]
        if names[0] == names[1]:
            raise ValueError("definition and link names must be distinct")
        if writer == "duckdb":
            db.execute("ATTACH ? AS _export (READ_WRITE)", [str(path)])
            db.execute(f"CREATE SCHEMA IF NOT EXISTS _export.{tables.schema}")
        for name, sql in zip(names, (definitions, links), strict=True):
            if writer == "duckdb":
                db.execute(f"CREATE TABLE _export.{name} AS {sql}")
            else:
                _copy(
                    db,
                    sql,
                    [],
                    "parquet",
                    path / (name.split(".")[-1].strip('"') + ".parquet"),
                )
        return
    if writer == "tree":
        _write_lines(path, enrichment_outline(db, tables.nodes, tables.pathways, kind))
        return
    if writer == "jsonld":
        graph = jsonld.enrichment(kind, _records(db, definitions), _records(db, links))
        _write_lines(path, jsonld.graph(graph))
        return
    query = "FROM _krang_stage ORDER BY document_id, node_id"
    if writer == "jsonl":
        _write_lines(
            path, (json.dumps(row, default=str) for row in _records(db, query))
        )
        return
    if writer in ("csv", "tsv"):
        # Keep structured steps and qualifying attributes parseable in flat files.
        nested = "steps" if kind == "pathways" else "attributes"
        query = f"SELECT * REPLACE (to_json({nested}) AS {nested}) {query}"
    _copy(db, query, [], writer, path)


def export(
    db: duckdb.DuckDBPyConnection,
    query: str,
    params: list,
    writer: str,
    path: Path | None,
    tree: Callable[[Node], str],
) -> None:
    if writer in ("duckdb", "pathways", "parquet-folder"):
        folder = path if writer == "parquet-folder" else None
        _write_layers(db, query, params, folder)
        if writer != "pathways":
            return
    # The other formats hold a single table, so they only contain nodes.
    query = (
        "SELECT * EXCLUDE (document, fmt), "
        f"unnest(krang(document, fmt), recursive := true) FROM ({query})"
    )
    if writer == "pathways":
        _write_lines(path, outline(db))
    elif writer in ("jsonl", "tree", "jsonld"):
        db.execute(query, params)
        if writer == "jsonld":
            _write_lines(path, jsonld.graph(jsonld.nodes(_records(db))))
        else:
            _write_lines(path, _lines(db, tree if writer == "tree" else None))
    else:
        if writer in ("csv", "tsv"):
            query = _delimited(query)
        _copy(db, query, params, writer, path)
