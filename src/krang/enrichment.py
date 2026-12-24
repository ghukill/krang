"""Relational enrichments of complete shreds. No source or persisted state required."""

from __future__ import annotations

from collections.abc import Iterable

import duckdb

from .model import Step
from .variants import _hash, _json, _label, skip_names

# Keep the full path during recursion: an embedded document can start inside
# text or an attribute. Only the final projection uses the owner's path.
# Python hashes and labels each distinct definition once, not once per node.
_PATHWAYS = """krang_pathways(src) AS TABLE
WITH RECURSIVE
  parts AS (
    SELECT document_id, node_id, parent_id,
           struct_pack(relationship, kind, name, namespace) AS part
    FROM query_table(src)
  ),
  walk AS (
    SELECT document_id, node_id, [part] AS lineage FROM parts WHERE parent_id = 0
    UNION ALL
    SELECT n.document_id, n.node_id, list_append(w.lineage, n.part)
    FROM parts n JOIN walk w
      ON n.document_id = w.document_id AND n.parent_id = w.node_id
  ),
  owners AS (
    SELECT document_id, node_id,
           IF(lineage[-1].kind IN ('text', 'attribute'), lineage[:-2], lineage) AS steps
    FROM walk
  ),
  definitions AS (
    SELECT steps, _krang_path_id(steps) AS pathway_id, _krang_label(steps) AS path,
           nodes
    FROM (
      SELECT steps, list(struct_pack(document_id, node_id)) AS nodes
      FROM owners WHERE len(steps) > 0 GROUP BY steps
    )
  )
SELECT node.document_id, node.node_id, pathway_id, path, steps
FROM (SELECT unnest(nodes) AS node, pathway_id, path, steps FROM definitions)
"""

# The document root has no definition. Neither does text owned by that root.
ELIGIBLE = (
    "parent_id IS NOT NULL AND NOT (parent_id = 0 AND kind IN ('text', 'attribute'))"
)

# Collect attributes before descending, including those that follow an
# embedding. Requalification never has to reconstruct the structural steps.
_ATTRIBUTES = f"""_krang_attributes(src, skips) AS TABLE
WITH RECURSIVE
  input_nodes AS (FROM query_table(src)),
  own AS (
    SELECT p.document_id, p.node_id,
           list(struct_pack(step := p.depth, name := a.name,
                            namespace := a.namespace, value := a.value)
                ORDER BY a.name, coalesce(a.namespace, '')) AS attrs
    FROM input_nodes a JOIN input_nodes p
      ON a.document_id = p.document_id AND a.parent_id = p.node_id
    WHERE a.kind = 'attribute' AND p.kind = 'element'
      AND NOT list_contains(skips, a.name)
    GROUP BY p.document_id, p.node_id
  ),
  local_attrs AS (
    SELECT document_id, node_id, parent_id, coalesce(attrs, []) AS attrs,
           ({ELIGIBLE}) AS eligible
    FROM input_nodes LEFT JOIN own USING (document_id, node_id)
  ),
  walk AS (
    SELECT document_id, node_id, attrs AS attributes, eligible
    FROM local_attrs WHERE parent_id IS NULL
    UNION ALL
    SELECT n.document_id, n.node_id, list_concat(w.attributes, n.attrs), n.eligible
    FROM local_attrs n JOIN walk w
      ON n.document_id = w.document_id AND n.parent_id = w.node_id
  )
SELECT document_id, node_id, attributes FROM walk WHERE eligible
"""

_COVERED = (
    "steps IS NOT NULL OR error('missing pathway links; run krang pathways first')"
)
# A pathway ID determines its steps, so it can stand in for them when grouping.
_IDENTIFY = """
  definitions AS (
    SELECT _krang_variant_id(steps, attributes) AS variant_id, pathway_id, attributes,
           nodes
    FROM (
      SELECT pathway_id, attributes, any_value(steps) AS steps,
             list(struct_pack(document_id, node_id)) AS nodes
      FROM qualified GROUP BY pathway_id, attributes
    )
  )
SELECT node.document_id, node.node_id, variant_id, pathway_id, attributes
FROM (
  SELECT unnest(nodes) AS node, variant_id, pathway_id, attributes FROM definitions
)
"""

_VARIANTS = f"""krang_variants(src, paths := 'pathways', links := 'node_pathways',
                              variant_skip_attribute := []::VARCHAR[]) AS TABLE
WITH
  qualified AS (
    SELECT document_id, node_id, pathway_id, steps, attributes
    FROM _krang_attributes(src, variant_skip_attribute)
    LEFT JOIN query_table(links) USING (document_id, node_id)
    LEFT JOIN query_table(paths) USING (pathway_id)
    WHERE {_COVERED}
  ),
{_IDENTIFY}"""

MACROS = (_PATHWAYS, _ATTRIBUTES, _VARIANTS)


def register_enrichment(db: duckdb.DuckDBPyConnection) -> None:
    """Use the same canonical definition bytes as the original layered exports."""
    # DuckDB shares Python scalar functions between connections to a file,
    # but each connection needs its own temporary macros.
    installed = set(
        db.sql("""
        SELECT database_name, function_name FROM duckdb_functions()
        WHERE (database_name = 'temp' AND function_name = 'krang_pathways')
           OR (database_name = 'system' AND function_name = '_krang_path_id')
    """).fetchall()
    )
    if ("temp", "krang_pathways") in installed:
        return
    if ("system", "_krang_path_id") not in installed:
        db.create_function(
            "_krang_path_id", lambda steps: _hash(_json(steps)), return_type="UBIGINT"
        )
        db.create_function(
            "_krang_label",
            lambda steps: "/".join(_label(Step(**s)) for s in steps),
            return_type="VARCHAR",
        )
        db.create_function(
            "_krang_variant_id",
            lambda steps, attrs: _hash(_json(steps) + _json(attrs)),
            return_type="UBIGINT",
        )
    for macro in MACROS:
        db.execute("CREATE TEMP MACRO " + macro)


def _input(nodes: duckdb.DuckDBPyRelation) -> duckdb.DuckDBPyRelation:
    # DuckDB 2 relations expose no public connection accessor. Register on the
    # relation's own connection, never on the module's default connection.
    db: duckdb.DuckDBPyConnection = nodes._con
    register_enrichment(db)
    if "document_id" not in nodes.columns:
        return nodes.project("1::BIGINT AS document_id, *")
    return nodes


def pathways(nodes: duckdb.DuckDBPyRelation) -> duckdb.DuckDBPyRelation:
    """Describe each linked occurrence in a relation of complete documents.

    An unkeyed relation is one document (document_id 1). Text and attributes
    share their owner's definition; the outer document root has no association.
    """
    result = _input(nodes).query("_nodes", "FROM krang_pathways('_nodes')")
    assert result is not None
    return result


def variants(
    nodes: duckdb.DuckDBPyRelation,
    pathways: duckdb.DuckDBPyRelation | None = None,
    *,
    variant_skip_attribute: str | Iterable[str] = (),
) -> duckdb.DuckDBPyRelation:
    """Qualify occurrences by their ancestors' and own XML/HTML attributes.

    Supply the occurrence relation from pathways() (or its persisted equivalent)
    on the same connection to reuse the structural work. Skips are per call.
    """
    skips = duckdb.ConstantExpression(sorted(skip_names(variant_skip_attribute)))
    nodes = _input(nodes)
    if pathways is None:
        pathways = nodes.query("_nodes", "FROM krang_pathways('_nodes')")
        assert pathways is not None
    attrs = nodes.query("_nodes", f"FROM _krang_attributes('_nodes', {skips})")
    assert attrs is not None
    result = (
        attrs.set_alias("qualifiers")
        .join(pathways, ["document_id", "node_id"], how="left")
        .filter(_COVERED)
        .query(
            "_qualified",
            f"WITH qualified AS (FROM _qualified), {_IDENTIFY}",
        )
    )
    assert result is not None
    return result
