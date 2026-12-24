"""Transactional writes for the incremental DuckDB commands.

The links, not a job log or a saved skip policy, determine what's pending.
Table comments identify CLI-owned outputs and their inputs so a rebuild can't
silently replace unrelated data. Names below are quoted, validated identifiers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import duckdb

from .enrichment import ELIGIBLE, register_enrichment
from .variants import skip_names

_KEY = "document_id, node_id"
_PROVENANCE = {
    "source_path": "VARCHAR",
    "source_record_number": "BIGINT",
    "source_document_id": "VARCHAR",
}
_PREFIX = "krang:v1:"


def _name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", value):
        raise ValueError(f"expected a simple SQL identifier, got {value!r}")
    return f'"{value.lower()}"'


@dataclass(frozen=True)
class Tables:
    schema: str
    nodes: str
    pathways: str
    node_pathways: str
    variants: str
    node_variants: str

    @classmethod
    def named(
        cls,
        schema: str = "main",
        nodes: str = "nodes",
        pathways: str = "pathways",
        node_pathways: str | None = None,
        variants: str = "variants",
        node_variants: str | None = None,
    ) -> Tables:
        schema = _name(schema)
        names = [
            nodes,
            pathways,
            node_pathways or f"node_{pathways}",
            variants,
            node_variants or f"node_{variants}",
        ]
        return cls(schema, *(f"{schema}.{_name(n)}" for n in names))

    def roles(self, kind: str) -> tuple[str, ...]:
        if kind == "nodes":
            return (self.nodes,)
        if kind == "pathways":
            return self.nodes, self.pathways, self.node_pathways
        return (
            self.nodes,
            self.pathways,
            self.node_pathways,
            self.variants,
            self.node_variants,
        )


def _existing_outputs(
    db: duckdb.DuckDBPyConnection, tables: Tables, kind: str, recreate: bool
) -> bool:
    """Check both output tables before touching either. Never adopt unrelated data."""
    roles = tables.roles(kind)
    if len(roles) != len(set(roles)):
        raise ValueError("input, definition and link tables must have distinct names")
    existing = {
        f'"{schema.lower()}"."{table.lower()}"': comment
        for schema, table, comment in db.sql(
            "SELECT schema_name, table_name, comment FROM duckdb_tables() "
            "WHERE database_name = current_database()"
        ).fetchall()
    }
    if kind == "variants":
        for name in (tables.pathways, tables.node_pathways):
            comment = existing.get(name)
            if (
                comment
                and comment.startswith(_PREFIX)
                and comment != _tag("pathways", tables.roles("pathways"), name)
            ):
                raise ValueError(f"{name} belongs to a different pathway output")
    outputs = roles if kind == "nodes" else roles[-2:]
    if not any(name in existing for name in outputs):
        return False
    for name in outputs:
        if existing.get(name) != _tag(kind, roles, name):
            raise ValueError(
                f"refusing to write {name}: not a matching Krang {kind} output"
            )
    if (
        recreate
        and kind == "nodes"
        and any(
            comment
            and comment.startswith(
                (
                    f"{_PREFIX}pathways:{tables.nodes}:",
                    f"{_PREFIX}variants:{tables.nodes}:",
                )
            )
            for comment in existing.values()
        )
    ):
        raise ValueError(
            "cannot recreate nodes with dependent pathways; choose another --nodes table"
        )
    return True


def _tag(kind: str, roles: tuple[str, ...], name: str) -> str:
    return _PREFIX + ":".join((kind, *roles, name))


def _create(
    db: duckdb.DuckDBPyConnection,
    tables: Tables,
    kind: str,
    name: str,
    select: str,
    key: str,
) -> None:
    db.execute(f"CREATE TABLE {name} AS {select} LIMIT 0")
    db.execute(f"ALTER TABLE {name} ADD PRIMARY KEY ({key})")
    tag = _tag(kind, tables.roles(kind), name)
    db.execute(f"COMMENT ON TABLE {name} IS '{tag}'")


def append_nodes(
    db: duckdb.DuckDBPyConnection,
    tables: Tables,
    query: str,
    params: list,
    *,
    selected: bool,
    recreate: bool,
    source_path: str | None = None,
    source_ids: bool = False,
) -> None:
    """Parse once. Give each document (not each input file or node) a new key."""
    db.begin()
    try:
        db.execute(f"CREATE SCHEMA IF NOT EXISTS {tables.schema}")
        exists = _existing_outputs(db, tables, "nodes", recreate)
        if selected:
            rows = f"""
                WITH selected AS MATERIALIZED (
                    SELECT unnest(krang(document, fmt), recursive := true) FROM ({query})
                ), ids AS (
                    SELECT document_id, uuid() AS id FROM selected GROUP BY document_id
                )
                SELECT ids.id AS document_id, selected.document_id AS source_record_number,
                       NULL::VARCHAR AS source_document_id, selected.* EXCLUDE (document_id)
                FROM selected JOIN ids USING (document_id)
            """
        else:
            # Assign keys before expanding records. Source IDs need not be unique.
            source_id = "source_document_id" if source_ids else "NULL::VARCHAR"
            rows = f"""
                SELECT id AS document_id, source_record_number, source_document_id,
                       unnest(nodes, recursive := true)
                FROM (
                    SELECT uuid() AS id, row_number() OVER () AS source_record_number,
                           {source_id} AS source_document_id, krang(document, fmt) AS nodes
                    FROM ({query})
                )
            """
        db.execute(
            f"""CREATE TEMP TABLE _krang_stage AS
                SELECT * EXCLUDE (source_record_number, source_document_id),
                       ?::VARCHAR AS source_path, source_record_number, source_document_id
                FROM ({rows})""",
            [source_path, *params],
        )
        if exists and recreate:
            db.execute(f"DROP TABLE {tables.nodes}")
        if not exists or recreate:
            _create(db, tables, "nodes", tables.nodes, "FROM _krang_stage", _KEY)
        else:
            # Existing Krang tables predate provenance. Never guess it for old rows.
            columns = db.table(tables.nodes).columns
            for name, dtype in _PROVENANCE.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE {tables.nodes} ADD COLUMN {name} {dtype}")
        db.execute(f"INSERT INTO {tables.nodes} BY NAME FROM _krang_stage")
        db.commit()
    except Exception:
        db.rollback()
        raise


def stage_enrichment(
    db: duckdb.DuckDBPyConnection,
    tables: Tables,
    kind: str,
    skips: list[str],
    *,
    pending: bool = False,
) -> None:
    """Evaluate once, over either complete pending documents or all input nodes."""
    register_enrichment(db)
    source = "_krang_pending" if pending else tables.nodes
    if kind == "pathways":
        query = f"FROM krang_pathways('{source}')"
    else:
        names = duckdb.ConstantExpression(sorted(skip_names(skips)))
        query = (
            f"FROM krang_variants('{source}', '{tables.pathways}', "
            f"'{tables.node_pathways}', {names})"
        )
    db.execute(f"CREATE TEMP TABLE _krang_stage AS {query}")


def projections(kind: str, missing: str = "") -> tuple[str, str]:
    """Split a staged occurrence relation into definitions and links."""
    ident = "pathway_id" if kind == "pathways" else "variant_id"
    source = f"FROM _krang_stage {missing}"
    return (
        f"SELECT * EXCLUDE ({_KEY}) {source}",
        f"SELECT {_KEY}, {ident} {source}",
    )


def _enrich(
    db: duckdb.DuckDBPyConnection,
    t: Tables,
    kind: str,
    skips: list[str],
    recreate: bool,
) -> None:
    definitions, links = t.roles(kind)[-2:]
    ident = "pathway_id" if kind == "pathways" else "variant_id"
    exists = _existing_outputs(db, t, kind, recreate)
    append = exists and not recreate
    # A missing link selects the *whole* document, not a pruned subtree.
    missing = f"ANTI JOIN {links} USING ({_KEY})" if append else ""
    db.execute(f"""
        CREATE TEMP TABLE _krang_pending AS FROM {t.nodes}
        SEMI JOIN (SELECT document_id FROM {t.nodes} {missing} WHERE {ELIGIBLE})
        USING (document_id)
    """)
    if kind == "variants":
        # Missing inputs are errors even when there's nothing to append.
        db.table(t.node_pathways)
        db.table(t.pathways)
    if append and not db.sql("FROM _krang_pending LIMIT 1").fetchall():
        return
    stage_enrichment(db, t, kind, skips, pending=True)
    defs, associations = projections(kind, missing)
    if exists and recreate:
        # On append-only nodes the same occurrence must retain its structural
        # ID. Otherwise rebuilding could leave existing variants dangling.
        if (
            kind == "pathways"
            and db.sql(f"FROM {links} EXCEPT {associations} LIMIT 1").fetchall()
        ):
            raise ValueError("cannot recreate pathways: existing links would change")
        db.execute(f"DROP TABLE {links}")
        db.execute(f"DROP TABLE {definitions}")
    if not append:
        _create(db, t, kind, definitions, defs, ident)
        _create(db, t, kind, links, associations, _KEY)
    # EXCEPT also deduplicates definitions within this batch. Different rows
    # for one ID must fail the primary key, not silently overwrite each other.
    db.execute(f"INSERT INTO {definitions} {defs} EXCEPT FROM {definitions}")
    db.execute(f"INSERT INTO {links} {associations}")


def enrich(
    db: duckdb.DuckDBPyConnection,
    tables: Tables,
    kind: str,
    *,
    skips: list[str],
    recreate: bool,
) -> None:
    db.begin()
    try:
        _enrich(db, tables, kind, skips, recreate)
        db.commit()
    except Exception:
        db.rollback()
        raise
