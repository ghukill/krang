import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from krang import ShredError, shred
from tests.test_cli import cli

FIXTURES = Path(__file__).parent / "fixtures" / "hello-world"
ORDER = "document_id, node_id"


class TestCollections(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    def test_array_members_match_json_lines_without_splitting_inner_arrays(self):
        records = ['{"x":-0,"x":1.2300e+400}', '[true,"猫"]', "null", "false"]
        data = " \n[" + ",\n".join(records) + "]"
        path = self.folder / "it's[1].json"
        path.write_text(data, encoding="utf-8")
        expected = shred("\n".join(records), format="jsonl").order(ORDER).fetchall()
        stream = io.BytesIO(data.encode("utf-16"))
        for nodes in (
            shred(path),
            shred(path, documents="$[*]"),
            shred(data),
            shred(stream),
            shred(data.encode()),
        ):
            self.assertEqual(nodes.order(ORDER).fetchall(), expected)
        self.assertFalse(stream.closed)
        self.assertEqual(len(shred("[]")), 0)
        result = cli("shred", path, "--to", "tree")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count(b"0 document ["), 4)
        self.assertIn(b'number "x" = 1.2300e+400', result.stdout)

    def test_explicit_boundaries_apply_to_the_original_envelope(self):
        file = FIXTURES / "hello-world.json"
        self.assertNotIn("document_id", shred(file).columns)
        self.assertEqual(
            shred(file, documents="$.items[*]").order(ORDER).fetchall(),
            shred(file.with_suffix(".jsonl")).order(ORDER).fetchall(),
        )
        self.assertEqual(
            shred(file, documents="$.items")
            .filter("node_id = 1")
            .project("document_id, kind")
            .fetchall(),
            [(1, "array")],
        )
        self.assertEqual(
            shred('{"items":[1,2],"source":"x"}', documents="$[*]")
            .filter("node_id=1")
            .order(ORDER)
            .project("kind")
            .fetchall(),
            [("array",), ("string",)],
        )
        data = '[{"x":1},{"x":2}]'
        self.assertEqual(
            shred(data, documents="$[1].x")
            .filter("node_id = 1")
            .project("value")
            .fetchall(),
            [("2",)],
        )
        whole = shred(data, single_document=True)
        self.assertNotIn("document_id", whole.columns)
        self.assertEqual(
            whole.filter("node_id=1").project("kind").fetchall(), [("array",)]
        )
        with self.assertRaises(ValueError):
            shred(data, single_document=True, documents="$[*]")

    def test_delimited_rows_keep_literal_headers_empty_and_extra_cells(self):
        path = self.folder / "test.csv"
        path.write_bytes(b'id,id,,name\r\n007,,42,"a,\r\nb",extra\r\n\r\nlast\r\n')
        nodes = shred(path)
        self.assertEqual(
            nodes.filter("node_id=1")
            .order(ORDER)
            .project("document_id, kind")
            .fetchall(),
            [(1, "object"), (2, "object"), (3, "object")],
        )
        self.assertEqual(
            nodes.filter("kind='string'")
            .order(ORDER)
            .project("document_id, name, value")
            .fetchall(),
            [
                (1, "id", "007"),
                (1, "id", ""),
                (1, "", "42"),
                (1, "name", "a,\r\nb"),
                (1, None, "extra"),
                (3, "id", "last"),
            ],
        )
        self.assertNotIn("document_id", shred(path, single_document=True).columns)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            shred(path, column="id")
        with self.assertRaisesRegex(ShredError, "invalid CSV"):
            shred('id\n1\n"unfinished', format="csv")
        self.assertEqual(len(shred("id\n", format="csv")), 0)

    def test_tsv_payload_and_source_id(self):
        path = self.folder / "records.tsv"
        path.write_text("id\tbody\n007\t<a/>\n007\t<b/>\n")
        result = cli(
            "shred",
            path,
            "--column",
            "body",
            "--document-id-column",
            "id",
            "-f",
            "xml",
            "--to",
            "jsonl",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(
            [
                (r["document_id"], r["source_document_id"], r["name"])
                for r in rows
                if r["node_id"]
            ],
            [(1, "007", "a"), (2, "007", "b")],
        )

    def parquet(self, select, *values):
        path = self.folder / "it's [1].parquet"
        with duckdb.connect() as db:
            db.execute(f"COPY ({select}) TO ? (FORMAT PARQUET)", [*values, str(path)])
        return path

    def test_parquet_rows_include_nested_and_null_fields_without_parsing_strings(self):
        path = self.parquet("""
            SELECT i AS id, {'tags': [true, false]} AS nested,
                   NULL AS missing, '<a/>' AS _krang_record
            FROM range(2) AS t(i)
        """)
        nodes = shred(path)
        self.assertEqual(
            nodes.filter("name='id' OR name='missing' OR name='_krang_record'")
            .order(ORDER)
            .project("document_id, kind, value")
            .fetchall(),
            [
                (1, "number", "0"),
                (1, "null", None),
                (1, "string", "<a/>"),
                (2, "number", "1"),
                (2, "null", None),
                (2, "string", "<a/>"),
            ],
        )
        self.assertEqual(len(nodes.filter("kind='boolean'")), 4)
        self.assertEqual(
            shred(path.read_bytes(), format="parquet").order(ORDER).fetchall(),
            nodes.order(ORDER).fetchall(),
        )
        for column in ("id", "missing field", 'x" FROM nope; --'):
            with self.assertRaises(ValueError):
                shred(path, column=column)
        with self.assertRaisesRegex(ValueError, "--column"):
            shred(path, format="xml")

    def test_single_column_parquet_shorthand_and_payload_boundaries(self):
        path = self.parquet("SELECT ? AS payload", "<item>猫</item>".encode("utf-16"))
        result = cli("shred", "-i", path, "-f", "xml", "--to", "tree")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('text = "猫"', result.stdout.decode())
        for fmt, payload in (
            ("json", '[{"x":1.00},{"x":-0}]'),
            ("csv", "id\n007\n008\n"),
        ):
            path = self.parquet("SELECT ? AS payload", payload)
            nodes = shred(path, format=fmt)
            self.assertEqual(
                nodes.order(ORDER).fetchall(),
                [
                    (1, *r)
                    for r in shred(payload, format=fmt, single_document=True)
                    .order("node_id")
                    .fetchall()
                ],
            )

    def test_incremental_provenance_is_separate_from_identity(self):
        path = self.parquet(
            """SELECT * FROM (VALUES ('007', ?), ('007', ?), (NULL, ?))
               AS t("record id", "a.b""c")""",
            b"<a/>",
            b"<b/>",
            b"<c/>",
        )
        target = self.folder / "out.duckdb"
        for flag in ("--document-id-column", "--docuent-id-column"):
            result = cli(
                "shred",
                path,
                "--column",
                'a.b"c',
                flag,
                "record id",
                "-f",
                "xml",
                "-o",
                target,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        for cmd in ("pathways", "variants"):
            result = cli(cmd, target)
            self.assertEqual(result.returncode, 0, result.stderr)
        with duckdb.connect(target, read_only=True) as db:
            self.assertEqual(
                db.sql("SELECT count(DISTINCT document_id) FROM nodes").fetchall(),
                [(6,)],
            )
            self.assertEqual(
                db.sql("""SELECT source_record_number, source_document_id, name, source_path
                       FROM nodes JOIN node_variants USING (document_id, node_id)
                       WHERE node_id=1 ORDER BY source_record_number""").fetchall(),
                [(1, "007", "a", str(path))] * 2
                + [(2, "007", "b", str(path))] * 2
                + [(3, None, "c", str(path))] * 2,
            )

    def test_append_preserves_older_nodes_with_unknown_provenance(self):
        target = self.folder / "old.db"
        result = cli("shred", "-", target, data=b"<old/>")
        self.assertEqual(result.returncode, 0, result.stderr)
        with duckdb.connect(target) as db:
            for name in ("source_path", "source_record_number", "source_document_id"):
                db.execute(f"ALTER TABLE nodes DROP COLUMN {name}")
        path = self.folder / "data.csv"
        path.write_text("id\n007\n")
        result = cli("shred", path, "--document-id-column", "id", target)
        self.assertEqual(result.returncode, 0, result.stderr)
        with duckdb.connect(target, read_only=True) as db:
            self.assertEqual(
                db.sql("""SELECT kind, source_path, source_record_number, source_document_id
                          FROM nodes WHERE node_id=1 ORDER BY kind""").fetchall(),
                [("element", None, None, None), ("object", str(path), 1, "007")],
            )

    def test_failed_collection_is_not_appended(self):
        target = self.folder / "out.db"
        result = cli("shred", "-", target, data=b"[1,2]")
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.parquet("SELECT * FROM (VALUES ('<a/>'), (NULL)) t(doc)")
        for result in (
            cli("shred", path, "--column", "doc", target),
            cli("shred", "-", target, data=b"[3,4,broken]"),
            cli("shred", "-", "-f", "csv", target, data=b'id\n3\n"unfinished'),
        ):
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(b"Traceback", result.stderr)
        with duckdb.connect(target, read_only=True) as db:
            self.assertEqual(db.sql("SELECT count(*) FROM nodes").fetchall(), [(4,)])
