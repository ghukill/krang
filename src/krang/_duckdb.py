"""Expose the parser through DuckDB scalar and table macros."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import cast

import duckdb

from ._embedded import Rule, index_rules
from ._model import Format, Node, ShredError
from ._output import text_value
from ._shred import _shreds
from ._variants import Definitions, skip_names

_NODE_SCHEMA = """
    node_id BIGINT, parent_id BIGINT, relationship VARCHAR, position BIGINT,
    depth INTEGER, kind VARCHAR, name {text}, value {text}, number_token VARCHAR,
    namespace VARCHAR, prefix VARCHAR, namespace_declarations MAP(VARCHAR, VARCHAR)
"""
# Converting nested Python objects to DuckDB structs is slow, so the UDF returns
# definitions as JSON text. The one-item list evaluates the UDF only once.
_LAYERS_MACRO = """krang_layers(doc, fmt) AS list_transform(
    [_krang_layers(doc, fmt)],
    lambda shred: {
        'nodes': shred.nodes,
        'pathways': from_json(shred.pathways, '[{
            "pathway_id": "UBIGINT", "path": "VARCHAR",
            "steps": [{"relationship": "VARCHAR", "kind": "VARCHAR",
                       "name": "VARCHAR", "namespace": "VARCHAR"}]
        }]'),
        'variants': from_json(shred.variants, '[{
            "variant_id": "UBIGINT", "pathway_id": "UBIGINT",
            "attributes": [{"step": "INTEGER", "name": "VARCHAR",
                            "namespace": "VARCHAR", "value": "VARCHAR"}]
        }]')
    }
)[1]"""
# Each Python UDF has a fixed return type. Dispatch by arity so only calls
# selecting documents add document_id. The selector is required on overload 2.
_MACROS = (
    """krang(doc, fmt) AS _krang(doc, fmt),
    (doc, fmt, documents, namespaces := map()) AS
        _krang_select(doc, fmt, documents, namespaces)""",
    """krang_rows(doc, fmt) AS TABLE (
        SELECT unnest(krang(doc, fmt), recursive := true)
    ), (doc, fmt, documents, namespaces := map()) AS TABLE (
        SELECT unnest(krang(doc, fmt, documents, namespaces), recursive := true)
    )""",
    _LAYERS_MACRO,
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
    variant_skip_attribute: str | Iterable[str] = (),
    _binary_text: bool = False,
) -> None:
    """Register krang(), krang_rows() and krang_layers() on this connection.

    SQL documents and namespaces override the registered selector and individual
    prefix bindings for that call. Selection adds a one-based document_id per
    match, scoped to the input value.

    krang_layers() returns nodes, pathways and variants from one parse. Attributes
    named in variant_skip_attribute stay in nodes but don't distinguish variants.
    """
    skip = skip_names(variant_skip_attribute)
    rules = index_rules(embedded)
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
        if not isinstance(document, (bytes, str)):
            raise TypeError("krang expects a text or binary document")
        format = None if fmt == "auto" else cast(Format, fmt)
        rows = []
        groups = _shreds(document, format, selector, prefixes, rules, on_skip)
        for i, nodes in enumerate(groups, 1):
            start = len(rows)
            if definitions is not None:
                nodes = list(nodes)
            for node in nodes:
                row = _row(node)
                if _binary_text:
                    # JSON and tree display can escape lone surrogates that
                    # DuckDB VARCHAR rejects. Keep those fields as bytes in transit.
                    for key in ("name", "value"):
                        if row[key] is not None:
                            row[key] = row[key].encode("utf-8", "surrogatepass")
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

    # Leave the first argument untyped (ANY) to accept BLOB, VARCHAR and JSON.
    def default_rows(document, fmt: str) -> list[dict]:
        return shred_rows(document, fmt, documents, bindings)

    def selected_rows(
        document, fmt: str, selector: str, overrides: dict[str, str]
    ) -> list[dict]:
        if not selector.strip():
            raise ValueError("empty documents selector")
        if any(not prefix or not uri for prefix, uri in overrides.items()):
            raise ValueError("namespace bindings require a nonempty prefix and URI")
        return shred_rows(document, fmt, selector, bindings | overrides)

    def layers(document, fmt: str) -> dict:
        found = Definitions(skip)
        return {
            "nodes": shred_rows(document, fmt, documents, bindings, found),
            "pathways": found.pathways_json(),
            "variants": found.variants_json(),
        }

    schema = _NODE_SCHEMA.format(text="BLOB" if _binary_text else "VARCHAR")
    selected_schema = "document_id BIGINT, " + schema
    default_schema = selected_schema if documents is not None else schema
    connection.create_function(
        "_krang",
        default_rows,
        return_type=f"STRUCT({default_schema})[]",
        side_effects=on_skip is not None,
    )
    connection.create_function(
        "_krang_select",
        selected_rows,
        return_type=f"STRUCT({selected_schema})[]",
        side_effects=on_skip is not None,
    )
    connection.create_function(
        "_krang_layers",
        layers,
        return_type=(
            f"STRUCT(nodes STRUCT({default_schema}, variant_id UBIGINT)[], "
            "pathways VARCHAR, variants VARCHAR)"
        ),
        side_effects=on_skip is not None,
    )
    for macro in _MACROS:
        connection.execute("CREATE TEMP MACRO " + macro)
