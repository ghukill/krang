"""Print the distinct pathways and variants of some documents, with counts."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field

import duckdb

from .output import display

_VALUE_LENGTH = 60
_NOISIEST = 10

# Text and attributes belong to their parent's variant, so count the parents.
_COUNTS = """
SELECT steps, attributes, {docs} AS docs, count(*) AS hits
FROM nodes JOIN variants USING (variant_id) JOIN pathways USING (pathway_id)
WHERE nodes.kind NOT IN ('attribute', 'text')
GROUP BY variant_id, steps, attributes ORDER BY min(nodes.rowid)
"""
_ATTRIBUTES = f"""
WITH names AS (
    SELECT a.name, count(DISTINCT a.value) AS n
    FROM (SELECT unnest(attributes) AS a FROM variants)
    GROUP BY a.name ORDER BY n DESC, a.name LIMIT {_NOISIEST}
)
SELECT names.name, n, count(DISTINCT {{
    'pathway_id': pathway_id,
    'attributes': [a FOR a IN attributes IF a.name <> names.name]
}}) AS variants
FROM names, variants GROUP BY ALL ORDER BY n DESC, names.name
"""


@dataclass(slots=True)
class _Place:
    counts: tuple[int, ...] | None = None
    children: dict[tuple, _Place] = field(default_factory=dict)


def _text(step: dict, parent: dict | None, attributes: list[tuple]) -> str:
    # Same words as the tree, except that every XML line would say "element".
    kind, name = step["kind"], step["name"]
    text = "" if kind == "element" else kind
    if name is not None:
        text += " " + (display(name) if step["relationship"] == "member" else name)
    if step["relationship"] == "item":
        text += " []"
    elif step["relationship"] in ("key", "value", "embedded"):
        text += f" [{step['relationship']}]"
    if kind == "element" and step["namespace"] != (parent and parent["namespace"]):
        text += f" xmlns={display(step['namespace'] or '')}"
    for name, value in attributes:
        if len(value) > _VALUE_LENGTH:
            value = value[:_VALUE_LENGTH] + "…"
        text += f" @{name}={display(value)}"
    return text.strip()


def _render(rows: list[tuple], many: bool) -> Iterator[str]:
    root = _Place()
    for steps, attributes, documents, hits in rows:
        place, parent = root, None
        for i, step in enumerate(steps, 1):
            own = [a for a in attributes if a["step"] == i]
            key = (*step.values(), *(tuple(a.values()) for a in own))
            line = _text(step, parent, [(a["name"], a["value"]) for a in own])
            place = place.children.setdefault((key, line), _Place())
            parent = step
        place.counts = (documents, hits) if many else (hits,)

    yield "    docs      hits" if many else "    hits"
    blank = " " * (18 if many else 8)
    stack = [(0, item) for item in reversed(root.children.items())]
    while stack:
        depth, ((_, line), place) = stack.pop()
        # An embedded document can hang off an attribute, which has no count.
        counts = "  ".join(f"{n:>8,}" for n in place.counts) if place.counts else blank
        yield f"{counts}  {'  ' * depth}{line}"
        stack.extend((depth + 1, item) for item in reversed(place.children.items()))


def enrichment_outline(
    db: duckdb.DuckDBPyConnection, nodes: str, paths: str, kind: str
) -> Iterator[str]:
    """Count structural occurrences, not their text and attribute links."""
    structural = kind == "pathways"
    join = "" if structural else f"JOIN {paths} USING (pathway_id)"
    attrs = "[]" if structural else "attributes"
    rows = db.sql(f"""
        SELECT steps, {attrs}, count(DISTINCT document_id), count(*)
        FROM _krang_stage {join}
        JOIN {nodes} n USING (document_id, node_id)
        WHERE n.kind NOT IN ('attribute', 'text')
        GROUP BY ALL ORDER BY min((document_id, node_id))
    """).fetchall()
    yield from _render(rows, True)
    yield ""
    yield f"{len(rows):,} {kind}"


def outline(db: duckdb.DuckDBPyConnection) -> Iterator[str]:
    """Yield one indented line per variant, then the attributes that split most."""
    many = "document_id" in db.table("nodes").columns
    docs = "count(DISTINCT document_id)" if many else "1"
    yield from _render(db.execute(_COUNTS.format(docs=docs)).fetchall(), many)
    pathways, variants = db.execute(
        "SELECT (SELECT count(*) FROM pathways), (SELECT count(*) FROM variants)"
    ).fetchall()[0]
    yield ""
    yield f"{pathways:,} pathways, {variants:,} variants"
    noisiest = db.execute(_ATTRIBUTES).fetchall()
    if noisiest:
        width = max(len(name) for name, _, _ in noisiest) + 1
        yield ""
        yield f"{'attribute':<{max(width, 9)}}  {'values':>8}  variants if skipped"
        for name, values, left in noisiest:
            yield f"{'@' + name:<{max(width, 9)}}  {values:>8,}  {left:>19,}"
