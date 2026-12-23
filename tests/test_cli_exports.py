import csv
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from krang.cli import main
from tests.test_cli import cli


class TestShredExports(unittest.TestCase):
    def test_node_writers_match_one_shot(self):
        source = b'{"x":-0,"x":1.2300e+400,"ok":false}'
        for fmt in ("jsonl", "tree", "csv", "tsv", "parquet"):
            with self.subTest(fmt=fmt):
                result = cli("shred", "-", "--to", fmt, data=source)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, cli("--to", fmt, data=source).stdout)

    def test_jsonld_document_scope_and_types(self):
        data = b'[{"n":1.2300e+400,"b":false},{"n":-0}]'
        result = cli("shred", "-", "--documents", "$[*]", "-t", "jsonld", data=data)
        self.assertEqual(result.returncode, 0, result.stderr)
        graph = json.loads(result.stdout)["@graph"]
        nodes = {row["@id"]: row for row in graph}
        self.assertEqual(len(nodes), 7)
        for row in graph:
            if row["node_id"]:
                parent = nodes[row["parent"]["@id"]]
                self.assertEqual(parent["document_id"], row["document_id"])
                self.assertEqual(parent["node_id"], row["parent_id"])
        self.assertEqual(
            [r["number_token"] for r in graph if r["kind"] == "number"],
            ["1.2300e+400", "-0"],
        )
        self.assertIs(next(r["value"] for r in graph if r["kind"] == "boolean"), False)
        xml = cli("--to", "json-ld", data=b'<r xmlns="urn:a"/>')
        self.assertEqual(
            json.loads(xml.stdout)["@graph"][1]["namespace_declarations"], {"": "urn:a"}
        )


class TestEnrichmentExports(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.dir / "source.duckdb"
        source = self.dir / "source.xml"
        source.write_text('<r id="same"><b type="a,b">one</b></r>')
        self.command("shred", source, self.db)
        self.command("shred", source, self.db)
        source.unlink()

    def command(self, *args, status=0):
        with (
            redirect_stderr(io.StringIO()) as err,
            redirect_stdout(io.StringIO()) as out,
        ):
            result = main(list(map(str, args)))
        self.assertEqual(result, status, err.getvalue())
        return out.getvalue()

    def test_export_all_without_changing_coverage_or_inheriting_skips(self):
        original = self.db.read_bytes()
        before = self.command("pathways", self.db, "--to", "jsonl")
        self.assertEqual(self.db.read_bytes(), original)
        self.command("pathways", self.db)
        self.command("variants", self.db, "--variant-skip-attribute", "id")
        enriched = self.db.read_bytes()
        self.assertEqual(self.command("pathways", self.db, "-o", "-"), before)
        paths = [json.loads(line) for line in before.splitlines()]
        self.assertEqual(len(paths), 10)
        self.assertEqual(len({p["document_id"] for p in paths}), 2)
        self.assertEqual({p["path"] for p in paths}, {"r", "r/b"})
        variants = [
            json.loads(line)
            for line in self.command("variants", self.db, "-t", "jsonl").splitlines()
        ]
        self.assertEqual(
            [(r["document_id"], r["node_id"], r["pathway_id"]) for r in variants],
            [(r["document_id"], r["node_id"], r["pathway_id"]) for r in paths],
        )
        self.assertTrue(all(v["attributes"][0]["name"] == "id" for v in variants))
        tree = self.command(
            "variants", self.db, "--tree", "--variant-skip-attribute", "type"
        )
        self.assertIn('r @id="same"', tree)
        self.assertNotIn("@type", tree)
        self.assertIn("2 variants", tree)
        self.assertEqual(self.db.read_bytes(), enriched)

    def test_delimited_nested_data_and_binary_stdout(self):
        self.command("pathways", self.db)
        before = self.db.read_bytes()
        for kind, field in (("pathways", "steps"), ("variants", "attributes")):
            with self.subTest(kind=kind):
                for fmt, delimiter in (("csv", ","), ("tsv", "\t")):
                    path = self.dir / f"{kind}.{fmt}"
                    self.assertEqual(self.command(kind, self.db, "-o", path), "")
                    with path.open(newline="") as stream:
                        rows = list(csv.DictReader(stream, delimiter=delimiter))
                    self.assertEqual(len(rows), 10)
                    self.assertEqual(
                        json.loads(rows[-1][field])[-1]["name"],
                        "b" if kind == "pathways" else "type",
                    )
                result = cli(kind, self.db, "--to", "parquet")
                self.assertEqual(result.returncode, 0, result.stderr)
                path = self.dir / f"{kind}.parquet"
                path.write_bytes(result.stdout)
                with duckdb.connect() as db:
                    parquet = db.read_parquet(str(path))
                    self.assertEqual(len(parquet), 10)
                    self.assertEqual(
                        parquet.order("document_id, node_id").to_dicts()[-1][field],
                        json.loads(rows[-1][field]),
                    )
        self.assertEqual(self.db.read_bytes(), before)

    def test_graph_definitions_link_the_same_occurrences(self):
        self.command("pathways", self.db)
        graphs = {}
        for kind in ("pathways", "variants"):
            path = self.dir / f"{kind}.jsonld"
            self.command(kind, self.db, "-o", path)
            graph = json.loads(path.read_text())["@graph"]
            self.assertEqual(len(graph), 12)
            definitions = {r["@id"]: r for r in graph if r["@type"] != "Node"}
            links = {r["@id"]: r for r in graph if r["@type"] == "Node"}
            self.assertEqual(len(links), 10)
            self.assertEqual(
                {r[kind[:-1]]["@id"] for r in links.values()}, set(definitions)
            )
            graphs[kind] = definitions, links
        paths, p_links = graphs["pathways"]
        variants, v_links = graphs["variants"]
        self.assertEqual(p_links.keys(), v_links.keys())
        for key, row in v_links.items():
            variant = variants[row["variant"]["@id"]]
            self.assertEqual(variant["pathway"], p_links[key]["pathway"])
            self.assertIn(variant["pathway"]["@id"], paths)

    def test_named_pair_exports_and_tree(self):
        self.command("pathways", self.db, "--pathways", "routes")
        before = self.db.read_bytes()
        options = [
            "--pathways",
            "routes",
            "--variants",
            "places",
            "--node-variants",
            "visits",
        ]
        tree = self.command("pathways", self.db, "--to", "tree")
        self.assertIn("2         2  r", tree)
        self.assertIn("2 pathways", tree)
        self.assertNotIn("@id", tree)
        target = self.dir / "out.duckdb"
        self.command("variants", self.db, *options, "-o", target)
        with duckdb.connect(target, read_only=True) as db:
            self.assertEqual(
                db.sql("SHOW TABLES").fetchall(), [("places",), ("visits",)]
            )
            self.assertEqual(len(db.table("places")), 2)
            self.assertEqual(len(db.table("visits")), 10)
        folder = self.dir / "split"
        self.command("variants", self.db, *options, "-o", str(folder) + "/")
        self.assertEqual(
            {p.name for p in folder.iterdir()}, {"places.parquet", "visits.parquet"}
        )
        self.assertEqual(self.db.read_bytes(), before)

    def test_failures_leave_input_and_existing_output_alone(self):
        target = self.dir / "keep.jsonl"
        target.write_text("keep")
        alias = self.dir / "alias"
        alias.hardlink_to(self.db)
        before = self.db.read_bytes()
        for options in (
            ("--to", "tree", "--recreate"),
            ("--to", "duckdb"),
            ("-o", alias),
            ("-o", self.db),
        ):
            result = cli("pathways", self.db, *options)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(result.stdout, b"")
        self.command("variants", self.db, "-o", target, status=1)
        self.command("pathways", self.db, "--to", "duckdb", "-o", target, status=1)
        self.assertEqual(target.read_text(), "keep")
        self.assertEqual(self.db.read_bytes(), before)
