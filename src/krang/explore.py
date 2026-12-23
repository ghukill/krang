"""Loopback-only browser for the pathways and variants in a trusted database."""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any

import duckdb

from .cli import table_options, tables_from
from .store import Tables

_PATHS = 18
_VALUES = 10
_ATTRIBUTES = "STRUCT(step INTEGER, name VARCHAR, namespace VARCHAR, value VARCHAR)[]"
_SORTS = {
    "docs": "docs DESC, filled > 0 DESC, hits DESC",
    "hits": "hits DESC, docs DESC",
    "rare": "docs, hits",
}

# An occurrence is any node except text and attributes, which belong to their
# parent. Nonblank text directly inside an element counts as its value.
_SETUP = """
CREATE TEMP TABLE docs AS
SELECT source, document_id, (row_number() OVER ())::INTEGER AS doc
FROM (SELECT DISTINCT source, document_id FROM occurrences);

CREATE TEMP TABLE usage AS
WITH counts AS (
    SELECT source, document_id, variant_id,
           count(*) FILTER (kind NOT IN ('attribute', 'text')) AS hits,
           count(*) FILTER (kind NOT IN ('attribute', 'text') AND value IS NOT NULL)
           + count(DISTINCT parent_id) FILTER (
               kind = 'text' AND trim(value, E' \\t\\r\\n') <> ''
           ) AS filled
    FROM occurrences WHERE variant_id IS NOT NULL GROUP BY ALL
)
SELECT source, doc, variant_id, hits, filled
FROM counts JOIN docs USING (source, document_id);

-- Independent loads may each have added the same definition.
CREATE TEMP TABLE definitions AS
SELECT DISTINCT ON (variant_id) variant_id, pathway_id, attributes FROM {variants};
CREATE TEMP TABLE structures AS
SELECT DISTINCT ON (pathway_id) pathway_id, path, steps FROM {pathways};
"""

# Attributes set on the last step only: descendants repeat inherited values.
_NAMES = """
SELECT source, a.name, count(DISTINCT a.value) AS n
FROM (SELECT DISTINCT source, variant_id FROM usage) JOIN (
    SELECT variant_id, unnest([a FOR a IN attributes IF a.step = len(steps)]) AS a
    FROM definitions JOIN structures USING (pathway_id)
) USING (variant_id)
GROUP BY ALL ORDER BY n, a.name
"""

_KEPT = "[a FOR a IN attributes IF list_contains(?::VARCHAR[], a.name)]"

_GROUP = f"""
CREATE OR REPLACE TEMP TABLE groups AS
WITH kept AS (
    SELECT variant_id, pathway_id, {_KEPT} AS attributes FROM definitions
), totals AS (
    SELECT source, pathway_id, attributes, count(DISTINCT variant_id) AS variants,
           count(DISTINCT doc) AS docs, sum(hits)::BIGINT AS hits,
           sum(filled)::BIGINT AS filled
    FROM usage JOIN kept USING (variant_id)
    WHERE ?::VARCHAR IS NULL OR source = ?
    GROUP BY ALL
)
SELECT totals.*, path, steps, lower(path || ' ' || array_to_string(
    ['@' || a.name || '="' || a.value || '"' FOR a IN attributes], ' ')) AS label
FROM totals JOIN structures USING (pathway_id)
"""

_PAGE = f"""
WITH page AS MATERIALIZED (
    SELECT document_id, node_id, kind, value FROM occurrences
    WHERE source = ? AND kind NOT IN ('attribute', 'text') AND variant_id IN (
        SELECT variant_id FROM definitions
        WHERE pathway_id = ?::UBIGINT AND {_KEPT} = ?::{_ATTRIBUTES}
    )
    ORDER BY document_id, node_id LIMIT {_VALUES} OFFSET ?
)
SELECT p.document_id, p.node_id, p.kind,
       coalesce(p.value, string_agg(c.value, '' ORDER BY c.node_id)
                         FILTER (c.kind = 'text')),
       list([c.name, c.value] ORDER BY c.node_id) FILTER (c.kind = 'attribute')
FROM page p LEFT JOIN occurrences c
  ON c.source = ? AND c.document_id = p.document_id AND c.parent_id = p.node_id
 AND c.kind IN ('attribute', 'text')
GROUP BY p.document_id, p.node_id, p.kind, p.value
ORDER BY p.document_id, p.node_id
"""


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _strings(value: object) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ValueError("expected a list of strings")
    return value


def _offset(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**53:
        raise ValueError("invalid offset")
    return value


class Explorer:
    def __init__(
        self, db: duckdb.DuckDBPyConnection, name: str, tables: Tables | None = None
    ) -> None:
        tables = tables or Tables.named()
        self._from = f"FROM {tables.nodes} n"
        self._variants = tables.variants
        try:
            columns = set(db.table(tables.nodes).columns)
            db.table(tables.pathways)
            db.table(tables.variants)
            if "variant_id" not in columns:
                db.table(tables.node_variants)
                self._from += (
                    f" LEFT JOIN {tables.node_variants} USING (document_id, node_id)"
                )
        except duckdb.CatalogException as exc:
            raise ValueError(
                "expected nodes, pathways and variants tables; "
                "run krang pathways and krang variants first"
            ) from exc
        self.db = db
        self.lock = threading.Lock()
        self.columns = columns
        # One shred has neither key, and Krang itself never adds a source.
        keys = ", ".join(
            f"{key}::VARCHAR AS {key}" if key in columns else f"{default} AS {key}"
            for key, default in (("source", "''"), ("document_id", "'1'"))
        )
        db.execute(
            f"CREATE TEMP VIEW occurrences AS SELECT {keys}, node_id, parent_id, "
            f"kind, name, value, variant_id {self._from}"
        )
        db.execute(_SETUP.format(pathways=tables.pathways, variants=tables.variants))
        self.sources: dict[str, dict[str, Any]] = {
            source: {"docs": docs, "attributes": []}
            for source, docs in db.execute(
                "SELECT source, count(*) FROM docs GROUP BY ALL ORDER BY ALL"
            ).fetchall()
        }
        if not self.sources:
            raise ValueError("the database contains no nodes")
        for source, attribute, n in db.execute(_NAMES).fetchall():
            self.sources[source]["attributes"].append([attribute, n])
        self.grouped: tuple | None = None
        template = files("krang").joinpath("explore.html").read_text(encoding="utf-8")
        index = {
            "database": name,
            "sources": self.sources,
            "keys": [key for key in ("source", "document_id") if key in columns],
            "pathPage": _PATHS,
            "valuePage": _VALUES,
        }
        # A literal </script> closes even a non-executable JSON script element.
        payload = json.dumps(index, separators=(",", ":")).replace("<", "\\u003c")
        self.html = template.replace("/*DATA*/", payload).encode()

    def paths(self, request: dict) -> dict:
        """List the groups left when only some attributes distinguish variants."""
        source = request["source"]
        if source is not None and source not in self.sources:
            raise ValueError("unknown source")
        names = sorted(set(_strings(request["attributes"])))
        words = _strings(request["search"])
        order = _SORTS[request["sort"]]
        offset = _offset(request["offset"])
        where = " AND ".join(["true", *["contains(label, ?)"] * len(words)])
        words = [word.lower() for word in words]
        with self.lock:
            if self.grouped != (source, names):
                self.grouped = None
                self.db.execute(_GROUP, [names, source, source])
                self.grouped = (source, names)
            summary = self.db.execute(
                "SELECT count(*), (SELECT count(*) FROM groups), "
                "count(DISTINCT source), coalesce(sum(hits), 0)::BIGINT "
                f"FROM groups WHERE {where}",
                words,
            ).fetchall()[0]
            rows = self.db.execute(
                "SELECT source, pathway_id::VARCHAR AS pathway_id, steps, attributes, "
                f"variants, docs, hits, filled FROM groups WHERE {where} "
                f"ORDER BY {order}, path, label, source, pathway_id "
                f"LIMIT {_PATHS} OFFSET {offset}",
                words,
            )
            fields = [column[0] for column in rows.description]
            found = [dict(zip(fields, row)) for row in rows.fetchall()]
        return {
            "matches": summary[0],
            "total": summary[1],
            "sources": summary[2],
            "hits": summary[3],
            "rows": [
                row | {"sql": self.query(row, names) + "\nORDER BY ALL;"}
                for row in found
            ],
        }

    def query(self, row: dict, names: list[str]) -> str:
        """Plain SQL for the values in a group, to run outside the explorer."""
        element = row["steps"][-1]["kind"] == "element"
        keys = [key for key in ("source", "document_id") if key in self.columns]
        lines = [
            f"SELECT {', '.join(f'n.{key}' for key in [*keys, 'node_id', 'value'])}",
            f"{self._from} JOIN {self._variants} v USING (variant_id)",
            f"WHERE v.pathway_id = {row['pathway_id']}",
        ]
        if "source" in self.columns:
            lines.append(f"  AND n.source = {_literal(row['source'])}")
        values: dict[tuple[int, str], list[str]] = {}
        for a in row["attributes"]:
            values.setdefault((a["step"], a["name"]), []).append(_literal(a["value"]))
        for (step, name), expected in values.items():
            lines.append(
                f"  AND [a.value FOR a IN v.attributes IF a.step = {step} "
                f"AND a.name = {_literal(name)}] = [{', '.join(expected)}]"
            )
        if names:
            enabled = ", ".join(map(_literal, names))
            lines.append(
                f"  AND len([a FOR a IN v.attributes IF a.name IN ({enabled})])"
                f" = {len(row['attributes'])}"
            )
        kinds = "= 'text'" if element else "NOT IN ('attribute', 'text')"
        return "\n".join([*lines, f"  AND n.kind {kinds}"])

    def values(self, request: dict) -> list:
        """Fetch one page of occurrences with their own text and attributes."""
        source, pathway_id = request["source"], request["pathway_id"]
        if source not in self.sources:
            raise ValueError("unknown source")
        if not isinstance(pathway_id, str) or not pathway_id.isdecimal():
            raise ValueError("invalid pathway")
        names = _strings(request["attributes"])
        kept = request["kept"]
        if not isinstance(kept, list):
            raise TypeError("invalid attributes")
        kept = [
            {
                "step": _offset(a["step"]),
                "name": a["name"],
                "namespace": a["namespace"],
                "value": a["value"],
            }
            for a in kept
        ]
        offset = _offset(request["offset"])
        with self.lock:
            return self.db.execute(
                _PAGE, [source, pathway_id, names, kept, offset, source]
            ).fetchall()


class _Handler(BaseHTTPRequestHandler):
    @property
    def app(self) -> ExplorerServer:
        assert isinstance(self.server, ExplorerServer)
        return self.server

    def log_message(self, format: str, *args: object) -> None:
        # Don't log the private launch URL or request data.
        pass

    def _allowed(self, suffix: str) -> bool:
        host = self.app.host
        return (
            self.path == self.app.route + suffix
            and self.headers.get("Host") == host
            and self.headers.get("Origin") in (None, f"http://{host}")
        )

    def _send(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'"
        )
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Browser switched paths before the previous page arrived.

    def do_GET(self) -> None:
        if not self._allowed(""):
            self.send_error(404)
            return
        self._send(self.app.explorer.html, "text/html; charset=utf-8")

    def do_POST(self) -> None:
        # Fixed queries only. The client never sends SQL.
        explorer = self.app.explorer
        for suffix, action in (("paths", explorer.paths), ("values", explorer.values)):
            if self._allowed(suffix):
                break
        else:
            self.send_error(404)
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if (
                not 0 < n <= 1_048_576
                or self.headers.get_content_type() != "application/json"
            ):
                raise ValueError("invalid request")
            result = action(json.loads(self.rfile.read(n)))
        except (KeyError, TypeError, ValueError, RecursionError):
            self.send_error(400)
            return
        except duckdb.Error:
            self.send_error(500)
            return
        body = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
        self._send(body, "application/json")


class ExplorerServer(ThreadingHTTPServer):
    def __init__(self, explorer: Explorer, port: int = 0) -> None:
        self.explorer = explorer
        self.route = f"/{secrets.token_urlsafe(24)}/"
        super().__init__(("127.0.0.1", port), _Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.url = f"http://{self.host}{self.route}"


def explore(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="krang explore",
        description="Browse the pathways in a trusted Krang database on localhost. Stop with Ctrl-C.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "database",
        type=Path,
        help="DuckDB file containing nodes, pathways and variants",
    )
    table_options(parser, "explore")
    parser.add_argument(
        "--no-browser", action="store_true", help="print the URL without opening it"
    )
    parser.add_argument(
        "--port", type=int, default=0, help="loopback port (default: automatic)"
    )
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        path = args.database.resolve(strict=True)
        if not path.is_file():
            raise ValueError(f"not a file: {path}")
        print(f"Loading pathways from {path} (read-only)...", file=sys.stderr)
        with (
            duckdb.connect(
                str(path), read_only=True, config={"enable_external_access": False}
            ) as db,
            ExplorerServer(
                Explorer(db, path.name, tables_from(args)), args.port
            ) as server,
        ):
            print(server.url, flush=True)
            print("Local explorer ready. Press Ctrl-C to stop.", file=sys.stderr)
            if not args.no_browser:
                try:
                    webbrowser.open(server.url)
                except (OSError, webbrowser.Error):
                    print("Open the URL above in your browser.", file=sys.stderr)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, duckdb.Error) as exc:
        print(f"krang explore: {exc}", file=sys.stderr)
        return 1
    return 0
