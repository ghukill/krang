"""DuckDB output and a SQL scalar function sharing the same node schema."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from itertools import islice
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, cast

from ._embedded import Rule, index_rules
from ._model import _COLUMNS, Format, Node, ShredError
from ._output import staged_file, text_row, text_value
from ._shred import _shreds

if TYPE_CHECKING:
    import duckdb

_NODE_SCHEMA = """
    node_id BIGINT, parent_id BIGINT, relationship VARCHAR, position BIGINT,
    depth INTEGER, kind VARCHAR, name {text}, value {text}, number_token VARCHAR,
    namespace VARCHAR, prefix VARCHAR, namespace_declarations MAP(VARCHAR, VARCHAR)
"""
_CREATE = f"CREATE TABLE nodes ({_NODE_SCHEMA.format(text='VARCHAR')})"
_ROWS_MACRO = """krang_rows(doc, fmt) AS TABLE
SELECT unnest(krang(doc, fmt), recursive := true)
"""
# Bind a list per column, not one query per node. Decode only the namespace
# map; even very large number tokens travel as ordinary strings.
_INSERT = "INSERT INTO nodes SELECT " + ", ".join(
    "unnest(?)::JSON::MAP(VARCHAR, VARCHAR)"
    if name == "namespace_declarations"
    else "unnest(?)"
    for name in _COLUMNS
)


def _row(node: Node) -> dict:
    row = node.to_dict()
    row["value"] = text_value(node)
    if ns := node.namespace_declarations:
        row["namespace_declarations"] = {"key": list(ns), "value": list(ns.values())}
    return row


def register_udf(
    connection: duckdb.DuckDBPyConnection,
    *,
    documents: str | None = None,
    namespaces: dict[str, str] | None = None,
    embedded: Iterable[Rule] = (),
    on_skip: Callable[[int, str], None] | None = None,
    _binary_text: bool = False,
) -> None:
    """Register krang(document, format) -> STRUCT[] and the krang_rows table macro.

    By default one list represents one document. A configured XPath or JSONPath
    adds a one-based document_id per match, scoped to the input value.
    """
    rules = index_rules(embedded)
    bindings = dict(namespaces or {})
    if documents is not None and not documents.strip():
        raise ValueError("empty --documents selector")
    if bindings and documents is None:
        raise ValueError("namespace bindings require --documents")

    # Let DuckDB bind the first argument as ANY so read_blob, JSON, Webbed
    # fragments and VARCHAR columns can all be used without lossy casts.
    def krang(document, fmt: str) -> list[dict]:
        if not isinstance(document, (bytes, str)):
            raise TypeError("krang expects a text or binary document")
        format = None if fmt == "auto" else cast(Format, fmt)
        rows = []
        groups = _shreds(document, format, documents, bindings, rules, on_skip)
        for i, nodes in enumerate(groups, 1):
            for node in nodes:
                row = _row(node)
                if _binary_text:
                    # JSON and tree display can escape lone surrogates that
                    # DuckDB VARCHAR rejects. Keep those fields as bytes in transit.
                    for key in ("name", "value"):
                        if row[key] is not None:
                            row[key] = row[key].encode("utf-8", "surrogatepass")
                if documents is not None:
                    row["document_id"] = i
                rows.append(row)
        if not rows:
            raise ShredError(f"no documents matched {documents!r}")
        return rows

    schema = _NODE_SCHEMA.format(text="BLOB" if _binary_text else "VARCHAR")
    if documents is not None:
        schema = "document_id BIGINT, " + schema
    connection.create_function(
        "krang",
        krang,
        return_type=f"STRUCT({schema})[]",
        side_effects=on_skip is not None,
    )
    connection.execute("CREATE TEMP MACRO " + _ROWS_MACRO)


def write_duckdb(nodes: Iterable[Node], destination: str | PathLike[str]) -> None:
    """Create a DuckDB file with a nodes table. Never replace an existing file."""
    import duckdb

    with staged_file(Path(destination), replace=False) as staged:
        try:
            with duckdb.connect(str(staged)) as connection:
                connection.execute(_CREATE)
                rows = map(text_row, nodes)
                while batch := list(islice(rows, 10_000)):
                    try:
                        connection.execute(_INSERT, list(zip(*batch)))
                    except RuntimeError as exc:
                        # DuckDB 1.4 raises a pybind11 cast error for lone surrogates.
                        raise ShredError(
                            f"cannot bind DuckDB values (strings require UTF-8): {exc}"
                        ) from exc
        except (duckdb.Error, UnicodeEncodeError) as exc:
            raise ShredError(f"cannot write DuckDB: {exc}") from exc
