"""Stream a structural JSON-LD 1.1 graph without interpreting source fields."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from urllib.parse import quote

_CONTEXT = {
    "@version": 1.1,
    "@vocab": "urn:krang:",
    "steps": {"@container": "@list"},
    "attributes": {"@container": "@list"},
    # Namespace prefixes are data, not JSON-LD terms.
    "namespace_declarations": {"@type": "@json"},
}


def graph(items: Iterable[dict]) -> Iterator[str]:
    yield '{"@context":' + json.dumps(_CONTEXT) + ',"@graph":['
    for i, item in enumerate(items):
        yield ("," if i else "") + json.dumps(item, default=str)
    yield "]}"


def nodes(rows: Iterable[dict]) -> Iterator[dict]:
    # Standalone shreds have no durable document identity. Scope blank node
    # labels to this graph and distinguish documents selected from one input.
    for row in rows:
        doc = json.dumps(row.get("document_id"), default=str).encode().hex()
        prefix = f"_:d{doc}n" if "document_id" in row else "_:n"
        row["@id"] = prefix + str(row["node_id"])
        row["@type"] = "Node"
        if row["parent_id"] is not None:
            row["parent"] = {"@id": prefix + str(row["parent_id"])}
        if row["kind"] == "boolean":
            row["value"] = row["value"] == "true"
        # Leave number tokens as strings: JSON-LD processors can round doubles.
        yield {k: v for k, v in row.items() if v is not None}


def enrichment(
    kind: str, definitions: Iterable[dict], links: Iterable[dict]
) -> Iterator[dict]:
    role = "pathway" if kind == "pathways" else "variant"
    key = role + "_id"
    for row in definitions:
        # The IDs are unsigned 64-bit integers, not necessarily safe JS numbers.
        row[key] = str(row[key])
        row["@id"] = f"urn:krang:{role}:{row[key]}"
        row["@type"] = role.title()
        if role == "variant":
            row["pathway_id"] = str(row["pathway_id"])
            row["pathway"] = {"@id": f"urn:krang:pathway:{row['pathway_id']}"}
        yield row
    for row in links:
        doc = quote(str(row["document_id"]), safe="")
        row["@id"] = f"urn:krang:node:{doc}:{row['node_id']}"
        row["@type"] = "Node"
        row[role] = {"@id": f"urn:krang:{role}:{row.pop(key)}"}
        yield row
