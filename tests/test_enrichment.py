import io
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import duckdb

from krang import Rule, Step, pathways, register_udf, shred, variants
from krang.cli import main
from krang.explore import Explorer
from krang.store import Tables
from krang.variants import _hash
from tests.test_cli import cli

FIXTURES = Path(__file__).parent / "fixtures" / "hello-world"


class TestRelations(unittest.TestCase):
    def test_reopened_shuffled_nodes_match_layered_exports(self):
        file = Path(self.enterContext(TemporaryDirectory())) / "proof.duckdb"
        rule = Rule(
            (
                Step("child", "element", "r", None),
                Step("attribute", "attribute", "data", None),
            ),
            "xml",
        )
        documents = [
            (fmt, (FIXTURES / f"hello-world.{fmt}").read_bytes())
            for fmt in ("xml", "json", "csv")
        ]
        documents.append(
            (
                "xml",
                b'<r xmlns:x="urn:x" data="&lt;p/&gt;" x:id="caf&#233;" id="2">ok</r>',
            )
        )
        expected_paths, expected_variants = [], []
        with duckdb.connect(file) as db:
            register_udf(db, embedded=[rule])
            for idx, (fmt, payload) in enumerate(documents):
                action = "INSERT INTO nodes" if idx else "CREATE TABLE nodes AS"
                db.execute(
                    f"{action} SELECT ? AS document_id, * FROM krang_rows(?, ?) ORDER BY node_id DESC",
                    [idx, payload, fmt],
                )
                [(layer,)] = db.execute(
                    "SELECT krang_layers(?, ?)", [payload, fmt]
                ).fetchall()
                paths = {p["pathway_id"]: p for p in layer["pathways"]}
                defs = {v["variant_id"]: v for v in layer["variants"]}
                for node in layer["nodes"]:
                    if node["variant_id"] is not None:
                        v = defs[node["variant_id"]]
                        key = (idx, node["node_id"])
                        expected_paths.append((*key, *paths[v["pathway_id"]].values()))
                        expected_variants.append((*key, *v.values()))
        with (
            duckdb.connect(file, read_only=True) as db,
            duckdb.connect(file, read_only=True) as other,
        ):
            self.assertEqual(db.sql("SHOW TABLES").fetchall(), [("nodes",)])
            nodes = db.table("nodes")
            linked = pathways(nodes)
            self.assertEqual(
                linked.order("document_id, node_id").fetchall(), expected_paths
            )
            self.assertEqual(
                variants(nodes, linked).order("document_id, node_id").fetchall(),
                expected_variants,
            )
            subset = other.query("FROM nodes WHERE document_id = 3")
            self.assertEqual(
                variants(subset).order("node_id").fetchall(),
                [v for v in expected_variants if v[0] == 3],
            )
            self.assertEqual(db.sql("SHOW TABLES").fetchall(), [("nodes",)])

    def test_single_document_and_parquet(self):
        nodes = shred('<a><b id="1">x</b><b id="2">y</b></a>')
        self.assertEqual(
            pathways(nodes).project("document_id").distinct().fetchall(), [(1,)]
        )
        file = Path(self.enterContext(TemporaryDirectory())) / "nodes.parquet"
        nodes.project("* EXCLUDE (variant_id)").write_parquet(str(file))
        with duckdb.connect() as db:
            stored = db.read_parquet(str(file))
            paths = pathways(stored).materialize()
            kept = variants(stored, paths)
            skipped = variants(stored, paths, variant_skip_attribute=["id", "x'y"])
            self.assertEqual(len(kept.project("variant_id").distinct()), 3)
            self.assertEqual(len(skipped.project("variant_id").distinct()), 2)
            self.assertEqual(
                skipped.project("attributes").distinct().fetchall(), [([],)]
            )
            with self.assertRaises(ValueError):
                variants(stored, variant_skip_attribute="")

    def test_sql_macros_reuse_named_relations(self):
        with duckdb.connect() as db:
            register_udf(db)
            db.execute("""
                CREATE TABLE n AS SELECT 'a' AS document_id, * FROM krang_rows('<x id="a"/>', 'xml');
                CREATE TEMP TABLE p AS WITH c AS (FROM n) FROM krang_pathways('c');
                CREATE TEMP VIEW defs AS SELECT DISTINCT pathway_id, steps FROM p;
                CREATE TEMP VIEW links AS SELECT document_id, node_id, pathway_id FROM p;
            """)
            actual = db.sql(
                "FROM krang_variants('n', 'defs', 'links', variant_skip_attribute := ['id']) ORDER BY node_id"
            )
            self.assertEqual(
                actual.fetchall(),
                variants(db.table("n"), variant_skip_attribute="id")
                .order("node_id")
                .fetchall(),
            )
            self.assertEqual(len(actual), 2)

    def test_definitions_are_hashed_once_not_once_per_node(self):
        nodes = shred("<a>" + '<b id="1">x</b>' * 500 + '<b id="2">y</b></a>')
        with patch("krang.enrichment._hash", wraps=_hash) as hashed:
            paths = pathways(nodes).materialize()
            self.assertEqual(hashed.call_count, 2)
            linked = variants(nodes, paths).materialize()
            self.assertEqual(hashed.call_count, 2 + 3)
        self.assertEqual(len(paths), len(nodes) - 1)
        self.assertEqual(
            linked.project("node_id, variant_id").order("node_id").fetchall(),
            nodes.filter("variant_id IS NOT NULL")
            .project("node_id, variant_id")
            .order("node_id")
            .fetchall(),
        )


class TestIncrementalCommands(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.file = str(folder / "store.db")
        self.source = folder / "a.xml"
        self.source.write_text('<r id="same"><a>one</a></r>')

    def run_ok(self, *args):
        with redirect_stderr(io.StringIO()) as err:
            result = main(list(map(str, args)))
        self.assertEqual(result, 0, err.getvalue())

    def run_error(self, *args):
        with redirect_stderr(io.StringIO()) as err:
            result = main(list(map(str, args)))
        self.assertEqual(result, 1)
        return err.getvalue()

    def test_append_and_policy_are_per_target_and_per_call(self):
        self.run_ok("shred", self.source, self.file)
        with duckdb.connect(self.file, read_only=True) as db:
            self.assertEqual(db.sql("SHOW TABLES").fetchall(), [("nodes",)])
            self.assertNotIn("variant_id", db.table("nodes").columns)
        self.run_ok("pathways", self.file)
        self.run_ok("variants", self.file, "--variant-skip-attribute", "id")
        self.source.write_text('<r id="same"><a>two</a></r>')
        self.run_ok("shred", self.source, "--output", self.file)
        self.source.unlink()
        self.assertIn("run krang pathways", self.run_error("variants", self.file))
        self.run_ok("pathways", self.file)
        self.run_ok("variants", self.file)
        # No recursive walk or hash functions should run on a no-op.
        with patch("krang.store.register_enrichment", side_effect=AssertionError):
            self.run_ok("pathways", self.file)
            self.run_ok("variants", self.file, "--variant-skip-attribute", "id")
        self.run_ok("variants", self.file, "--variants", "all_attrs")
        with duckdb.connect(self.file, read_only=True) as db:
            self.assertEqual(
                db.sql(
                    "SELECT count(*), count(DISTINCT document_id) FROM nodes"
                ).fetchall(),
                [(10, 2)],
            )
            for table, count in (
                ("pathways", 2),
                ("node_pathways", 8),
                ("variants", 4),
                ("node_variants", 8),
                ("all_attrs", 2),
                ("node_all_attrs", 8),
            ):
                self.assertEqual(len(db.table(table)), count, table)
            self.assertEqual(
                db.sql("""
                SELECT value, len(attributes) FROM nodes
                JOIN node_variants USING (document_id, node_id) JOIN variants USING (variant_id)
                WHERE kind = 'text' ORDER BY value
            """).fetchall(),
                [("one", 0), ("two", 1)],
            )
        self.run_ok(
            "variants", self.file, "--recreate", "--variant-skip-attribute", "id"
        )
        with duckdb.connect(self.file, read_only=True) as db:
            self.assertEqual(
                db.sql("SELECT len(attributes) FROM variants").fetchall(), [(0,), (0,)]
            )
            self.assertEqual(len(db.table("node_all_attrs")), 8)
            self.assertEqual(len(db.table("node_pathways")), 8)

    def test_missing_link_uses_whole_document_and_rebuild_protects_variants(self):
        self.run_ok("shred", self.source, self.file)
        self.run_ok("pathways", self.file)
        self.run_ok("variants", self.file)
        sql = "FROM node_variants ORDER BY node_id"
        with duckdb.connect(self.file) as db:
            original = db.sql(sql).fetchall()
            # Text inherits an attribute two levels above it. Repairing just
            # this link must not lose the lineage or duplicate the others.
            db.execute("DELETE FROM node_variants WHERE node_id = 4")
        self.run_ok("variants", self.file)
        self.run_ok("pathways", self.file, "--recreate")
        with duckdb.connect(self.file) as db:
            self.assertEqual(db.sql(sql).fetchall(), original)
            links = db.sql("FROM node_pathways ORDER BY node_id").fetchall()
            db.execute("UPDATE nodes SET name = 'changed' WHERE node_id = 1")
        self.assertIn(
            "existing links", self.run_error("pathways", self.file, "--recreate")
        )
        with duckdb.connect(self.file, read_only=True) as db:
            self.assertEqual(
                db.sql("FROM node_pathways ORDER BY node_id").fetchall(), links
            )
            self.assertEqual(db.sql(sql).fetchall(), original)

    def test_selector_custom_schema_and_explorer(self):
        args = ["--schema", "sea", "--nodes", "barnacles"]
        source = FIXTURES / "hello-world.xml"
        self.run_ok("shred", source, "--documents", "//item", self.file, *args)
        args += ["--pathways", "limpets", "--node-pathways", "where_at"]
        self.run_ok("pathways", self.file, *args)
        self.run_ok("variants", self.file, *args, "--variants", "details")
        with duckdb.connect(self.file, read_only=True) as db:
            self.assertEqual(
                db.sql(
                    "SELECT count(DISTINCT document_id) FROM sea.barnacles"
                ).fetchall(),
                [(2,)],
            )
            self.assertEqual(len(db.table("sea.where_at")), 16)
            tables = Tables.named("sea", "barnacles", "limpets", "where_at", "details")
            explorer = Explorer(db, "sample", tables)
            rows = explorer.paths(
                {
                    "source": "",
                    "attributes": [],
                    "search": ["goober"],
                    "sort": "hits",
                    "offset": 0,
                }
            )["rows"]
            self.assertEqual(
                sorted(row[-1] for row in db.sql(rows[0]["sql"]).fetchall()),
                ["101", "42"],
            )
        self.assertIn(
            "dependent",
            self.run_error(
                "shred",
                source,
                self.file,
                "--schema",
                "sea",
                "--nodes",
                "barnacles",
                "--recreate",
            ),
        )

    def test_failures_do_not_replace_or_pollute_database(self):
        self.run_error("pathways", self.file)
        self.assertFalse(Path(self.file).exists())
        with duckdb.connect(self.file) as db:
            db.execute("CREATE TABLE nodes AS SELECT 'keep' AS value")
        self.assertIn(
            "refusing", self.run_error("shred", self.source, self.file, "--recreate")
        )
        self.run_ok("shred", self.source, self.file, "--nodes", "other")
        self.source.write_text("<valid/>oops")
        self.run_error(
            "shred", self.source, self.file, "--nodes", "other", "--recreate"
        )
        with duckdb.connect(self.file) as db:
            self.assertEqual(db.sql("FROM nodes").fetchall(), [("keep",)])
            self.assertEqual(len(db.table("other")), 5)
            db.execute("CREATE TABLE node_pathways AS SELECT 7 AS keep")
        self.run_error("pathways", self.file, "--nodes", "other", "--recreate")
        with duckdb.connect(self.file, read_only=True) as db:
            self.assertEqual(db.sql("FROM node_pathways").fetchall(), [(7,)])
            self.assertNotIn(("pathways",), db.sql("SHOW TABLES").fetchall())

    def test_json_lines_get_fresh_uuids_and_append_atomically(self):
        source = self.source.with_suffix(".jsonl")
        source.write_text('{"n":-0,"n":2.00}\n{"n":3}\n')
        self.run_ok("shred", source, "-o", self.file)
        self.run_ok("shred", source, "-o", self.file)
        source.write_text('{"n":4}\n{"bad":')
        self.run_error("shred", source, self.file)
        with duckdb.connect(self.file, read_only=True) as db:
            self.assertEqual(
                db.sql("""
                    SELECT typeof(document_id), list(node_id ORDER BY node_id),
                           list(number_token ORDER BY node_id) FILTER (WHERE name = 'n')
                    FROM nodes GROUP BY document_id ORDER BY count(*)
                """).fetchall(),
                [("UUID", [0, 1, 2], ["3"])] * 2
                + [("UUID", [0, 1, 2, 3], ["-0", "2.00"])] * 2,
            )

    def test_target_required_and_stdin(self):
        for args in [(self.source,), (self.source, self.file, "-o", self.file)]:
            self.assertEqual(cli("shred", *args).returncode, 2)
        self.assertNotEqual(cli("shred", "-", self.file, data=b"<bad>").returncode, 0)
        self.assertFalse(Path(self.file).exists())
        result = cli("shred", "-", self.file, data=b'{"x":-0,"x":2.00}')
        self.assertEqual(result.returncode, 0, result.stderr)
        with duckdb.connect(self.file, read_only=True) as db:
            self.assertEqual(
                db.sql(
                    "SELECT value FROM nodes WHERE name='x' ORDER BY node_id"
                ).fetchall(),
                [("-0",), ("2.00",)],
            )
