import io
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from krang import Rule, Step, shred, with_paths
from tests.test_cli import cli


class TestRelation(unittest.TestCase):
    def test_snapshot_survives_source_removal_and_supports_native_exports(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "cat's record.xml"
            path.write_bytes('<t xmlns="urn:t">猫</t>'.encode("utf-16"))
            nodes = shred(path)
            path.unlink()
            self.assertIsInstance(nodes, duckdb.DuckDBPyRelation)
            texts = nodes.filter("kind = 'text'").project("value")
            self.assertEqual(texts.fetchall(), [("猫",)])
            self.assertEqual(
                nodes.filter("node_id = 1")
                .project("namespace_declarations")
                .fetchall(),
                [({"": "urn:t"},)],
            )
            target = str(Path(tmp) / "text.csv")
            texts.write_csv(target, header=True)
            self.assertEqual(Path(target).read_text().splitlines(), ["value", "猫"])

    def test_file_paths_are_not_globs(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "xml[1].xml"
            path.write_text("<one/>")
            path.with_name("xml1.xml").write_text("<two/>")
            names = shred(path).filter("kind = 'element'").project("name")
            self.assertEqual(names.fetchall(), [("one",)])
            result = cli(path, "--to", "tree")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, b"0 document\n  1 element one\n")

    def test_literal_bytes_and_streams_share_the_sql_schema(self):
        data = '{"x":-0,"x":1.2300e+400,"x":false,"x":null}'
        for source in (
            data,
            data.encode(),
            io.StringIO(data),
            io.BytesIO(data.encode()),
        ):
            with self.subTest(source=source):
                nodes = shred(source)
                self.assertEqual(
                    nodes.filter("name = 'x'")
                    .order("node_id")
                    .project("kind, value, number_token")
                    .fetchall(),
                    [
                        ("number", "-0", "-0"),
                        ("number", "1.2300e+400", "1.2300e+400"),
                        ("boolean", "false", None),
                        ("null", None, None),
                    ],
                )
                if isinstance(source, (io.BytesIO, io.StringIO)):
                    self.assertFalse(source.closed)
                pairs = list(with_paths(nodes.order("node_id DESC")))
                self.assertEqual(
                    [n.value for n, _ in pairs[2:]],
                    [Decimal("-0"), Decimal("1.2300e+400"), False, None],
                )
                self.assertEqual(pairs[2][1], pairs[3][1])

    def test_json_lines_match_individual_json_shreds(self):
        records = ['{"x":-0,"x":1.2300e+400}', '[true,"猫"]', "null"]
        data = "\r\n\n".join(records)
        expected = [
            (i, *row)
            for i, record in enumerate(records, 1)
            for row in shred(record, single_document=True).order("node_id").fetchall()
        ]
        path = Path(self.enterContext(TemporaryDirectory())) / "it's[1].NDJSON"
        path.write_text(data, encoding="utf-8")
        path.with_name("it's1.NDJSON").write_text("not JSON")
        stream = io.BytesIO(data.encode())
        for nodes in (
            shred(path),
            shred(data, format="jsonl"),
            shred(stream, format="ndjson"),
        ):
            self.assertEqual(nodes.order("document_id, node_id").fetchall(), expected)
        self.assertFalse(stream.closed)

    def test_json_lines_already_define_document_boundaries(self):
        with self.assertRaisesRegex(ValueError, "JSON Lines"):
            shred(b"[1]\n[2]", format="jsonl", documents="$[*]")
        with self.assertRaisesRegex(ValueError, "JSON Lines"):
            shred(sql="SELECT 'true' AS document", format="ndjson")

    def test_selection_and_registration_are_isolated(self):
        xml = '<c xmlns="urn:o"><t>cat</t><t>dog</t></c>'
        matches = shred(xml, documents="/o:c/o:t", namespaces={"o": "urn:o"})
        whole = shred(xml)
        self.assertNotIn("document_id", whole.columns)
        self.assertEqual(
            matches.filter("kind = 'text'")
            .order("document_id")
            .project("document_id, node_id, value")
            .fetchall(),
            [(1, 2, "cat"), (2, 2, "dog")],
        )
        with self.assertRaisesRegex(ValueError, "one document"):
            list(with_paths(matches))
        second = matches.filter("document_id = 2").project("* EXCLUDE (document_id)")
        self.assertEqual(list(with_paths(second))[-1][0].value, "dog")
        self.assertEqual(
            shred("[1,2]", documents="$[*]")
            .filter("kind = 'number'")
            .order("document_id")
            .project("document_id, value")
            .fetchall(),
            [(1, "1"), (2, "2")],
        )

    def test_early_validation_and_one_callback_per_skipped_occurrence(self):
        skipped = []
        rule = Rule((Step("child", "string", None, None),), "json")
        nodes = shred(
            '"bad"', embedded=[rule], on_skip=lambda node_id, _: skipped.append(node_id)
        )
        self.assertEqual(skipped, [1])
        self.assertEqual(nodes.fetchall(), nodes.fetchall())
        self.assertEqual(skipped, [1])
        with self.assertRaisesRegex(duckdb.Error, "invalid XML"):
            shred("<a><b/>" + " " * 70000 + "</wrong>")
        with self.assertRaisesRegex(duckdb.Error, "no documents"):
            shred("[]", documents="$[*]")

    def test_sql_and_read_only_database_source(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "records.duckdb"
            with duckdb.connect(str(path)) as db:
                db.execute(
                    "CREATE TABLE records AS FROM (VALUES ('a', 'null'), ('b', NULL), ('c', 'null')) t(id, payload)"
                )
            rows = shred(
                path,
                sql="SELECT id AS document_id, payload AS document FROM src.records",
            )
            self.assertEqual(
                rows.filter("kind = 'null'")
                .order("document_id")
                .project("document_id, node_id")
                .fetchall(),
                [("a", 1), ("c", 1)],
            )
            with duckdb.connect(str(path)) as db:
                self.assertEqual(db.execute("SHOW TABLES").fetchall(), [("records",)])
        self.assertEqual(
            shred(sql="SELECT 'true' AS document").project("document_id").fetchall(),
            [(1,), (1,)],
        )
        with self.assertRaises(ValueError):
            shred(sql="SELECT '[]' AS document", documents="$[*]")
        with self.assertRaises(TypeError):
            shred("query.sql", sql="SELECT 1 AS document")
