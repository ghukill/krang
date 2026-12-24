"""Expose the parser through DuckDB scalar and table macros."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import cast

import duckdb

from .embedded import Rule, index_rules
from .enrichment import register_enrichment
from .model import Format, Node, ShredError
from .output import text_value
from .parse import ParseOptions, _shreds
from .parse_csv import DelimitedRow
from .variants import Definitions, skip_names

_NODE = {
    "node_id": "BIGINT",
    "parent_id": "BIGINT",
    "relationship": "VARCHAR",
    "position": "BIGINT",
    "depth": "INTEGER",
    "kind": "VARCHAR",
    "name": "VARCHAR",
    "value": "VARCHAR",
    "number_token": "VARCHAR",
    "namespace": "VARCHAR",
    "prefix": "VARCHAR",
    "namespace_declarations": "MAP(VARCHAR, VARCHAR)",
}
_SELECTED = {"document_id": "BIGINT"} | _NODE
_PATHWAY = {
    "pathway_id": "UBIGINT",
    "path": "VARCHAR",
    "steps": [
        dict.fromkeys(("relationship", "kind", "name", "namespace"), "VARCHAR"),
    ],
}
_VARIANT = {
    "variant_id": "UBIGINT",
    "pathway_id": "UBIGINT",
    "attributes": [
        {
            "step": "INTEGER",
            "name": "VARCHAR",
            "namespace": "VARCHAR",
            "value": "VARCHAR",
        }
    ],
}
# Not escaped, so DuckDB rejects a lone surrogate instead of storing an escape.
_json = json.JSONEncoder(separators=(",", ":"), ensure_ascii=False).encode


def macros(*, documents: bool = False, binary: bool = False) -> tuple[str, ...]:
    """Define the public SQL functions on top of the registered UDFs.

    Converting many Python objects to DuckDB structs is slow. The UDFs return
    one JSON text per document instead, and DuckDB unpacks it.
    """

    def unpack(call: str, shape: list | dict) -> str:
        # Unlike from_json, strict raises on a mismatch rather than storing NULL.
        return f"from_json_strict({call}, '{json.dumps(shape)}')"

    default = _SELECTED if documents else _NODE
    nodes = "_krang(doc, fmt)"
    selected = "_krang_select(doc, fmt, documents, namespaces)"
    if not binary:
        nodes = unpack(nodes, [default])
        selected = unpack(selected, [_SELECTED])
    layers = {
        "nodes": [default | {"variant_id": "UBIGINT"}],
        "pathways": [_PATHWAY],
        "variants": [_VARIANT],
    }
    # Each function has a fixed return type. Dispatch by arity so only calls
    # selecting documents add document_id. The selector is required on overload 2.
    return (
        f"""krang(doc, fmt) AS {nodes},
        (doc, fmt, documents, namespaces := map()) AS {selected}""",
        """krang_rows(doc, fmt) AS TABLE (
            SELECT unnest(krang(doc, fmt), recursive := true)
        ), (doc, fmt, documents, namespaces := map()) AS TABLE (
            SELECT unnest(krang(doc, fmt, documents, namespaces), recursive := true)
        )""",
        f"krang_layers(doc, fmt) AS {unpack('_krang_layers(doc, fmt)', layers)}",
    )


def _row(node: Node) -> dict:
    row = node.to_dict()
    row["value"] = text_value(node)
    return row


def _binary_rows(rows: list[dict]) -> list[dict]:
    # JSON and tree display can escape lone surrogates that DuckDB VARCHAR
    # rejects. Keep those fields as bytes in transit, in structs.
    for row in rows:
        for key in ("name", "value"):
            if row[key] is not None:
                row[key] = row[key].encode("utf-8", "surrogatepass")
        if ns := row["namespace_declarations"]:
            row["namespace_declarations"] = {
                "key": list(ns),
                "value": list(ns.values()),
            }
    return rows


def register_udf(
    connection: duckdb.DuckDBPyConnection,
    *,
    documents: str | None = None,
    namespaces: dict[str, str] | None = None,
    embedded: Iterable[Rule] = (),
    on_skip: Callable[[int, str], None] | None = None,
    variant_skip_attribute: str | Iterable[str] = (),
    preserve_whitespace: bool = False,
    header: bool = True,
    _binary_text: bool = False,
) -> None:
    """Register the parser and stored-node enrichment macros on this connection.

    krang_pathways(nodes) and krang_variants(nodes, paths, links) take table
    names and return one definition per associated occurrence.

    SQL documents and namespaces override the registered selector and individual
    prefix bindings for that call. Selection adds a one-based document_id per
    match, scoped to the input value. Set preserve_whitespace=True to keep
    XML whitespace-only text nodes containing a newline. CSV and TSV use the
    first row as names; pass header=False to read all rows as arrays.

    krang_layers() returns nodes, pathways and variants from one parse. Attributes
    named in variant_skip_attribute stay in nodes but don't distinguish variants.
    """
    skip = skip_names(variant_skip_attribute)
    rules = index_rules(embedded)
    options = ParseOptions(header=header, preserve_whitespace=preserve_whitespace)
    bindings = dict(namespaces or {})
    if documents is not None and not documents.strip():
        raise ValueError("empty --documents selector")
    if bindings and documents is None:
        raise ValueError("namespace bindings require --documents")

    def shred_rows(
        document,
        fmt: str,
        selector: str | None,
        prefixes: dict[str, str],
        definitions: Definitions | None = None,
    ) -> list[dict]:
        if fmt == "csv-row" and isinstance(document, dict) and selector is None:
            document = DelimitedRow(**document)
        elif not isinstance(document, (bytes, str)):
            raise TypeError("krang expects a text or binary document")
        format = None if fmt == "auto" else cast(Format, fmt)
        rows = []
        groups = _shreds(document, format, selector, prefixes, rules, on_skip, options)
        for i, nodes in enumerate(groups, 1):
            start = len(rows)
            if definitions is not None:
                nodes = list(nodes)
            for node in nodes:
                row = _row(node)
                if selector is not None:
                    row["document_id"] = i
                rows.append(row)
            if definitions is not None:
                for row, variant_id in zip(
                    rows[start:], definitions.assign(cast(list, nodes))
                ):
                    row["variant_id"] = variant_id
        if not rows:
            raise ShredError(f"no documents matched {selector!r}")
        return rows

    encode = _binary_rows if _binary_text else _json

    # Leave the first argument untyped (ANY) to accept BLOB, VARCHAR and JSON.
    def default_nodes(document, fmt: str) -> str | list[dict]:
        return encode(shred_rows(document, fmt, documents, bindings))

    def selected_nodes(
        document, fmt: str, selector: str, overrides: dict[str, str]
    ) -> str | list[dict]:
        if not selector.strip():
            raise ValueError("empty documents selector")
        if any(not prefix or not uri for prefix, uri in overrides.items()):
            raise ValueError("namespace bindings require a nonempty prefix and URI")
        return encode(shred_rows(document, fmt, selector, bindings | overrides))

    def layers(document, fmt: str) -> str:
        found = Definitions(skip)
        nodes = _json(shred_rows(document, fmt, documents, bindings, found))
        return (
            f'{{"nodes":{nodes},"pathways":{found.pathways_json()},'
            f'"variants":{found.variants_json()}}}'
        )

    def nodes_type(columns: dict[str, str]) -> str:
        if not _binary_text:
            return "VARCHAR"
        columns = columns | {"name": "BLOB", "value": "BLOB"}
        return f"STRUCT({', '.join(map(' '.join, columns.items()))})[]"

    for name, function, return_type in (
        (
            "_krang",
            default_nodes,
            nodes_type(_NODE if documents is None else _SELECTED),
        ),
        ("_krang_select", selected_nodes, nodes_type(_SELECTED)),
        ("_krang_layers", layers, "VARCHAR"),
    ):
        connection.create_function(
            name, function, return_type=return_type, side_effects=on_skip is not None
        )
    register_enrichment(connection)
    for macro in macros(documents=documents is not None, binary=_binary_text):
        connection.execute("CREATE TEMP MACRO " + macro)
