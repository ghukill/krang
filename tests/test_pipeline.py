import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from krang import Rule, Step, register_udf
from tests.test_cli import cli


class TestSQL(unittest.TestCase):
    def test_table_macro_exposes_columns_and_accepts_a_blob(self):
        with duckdb.connect() as db:
            register_udf(db)
            rows = db.execute(
                "SELECT node_id, parent_id, value FROM krang_rows(?, 'auto')",
                ["<item>猫</item>".encode("utf-16")],
            ).fetchall()
            self.assertEqual(rows, [(0, None, None), (1, 0, None), (2, 1, "猫")])

    def test_xml_selection_rebases_and_preserves_namespaces_and_mixed_content(self):
        with duckdb.connect() as db:
            register_udf(db, documents="/o:c/o:r[@id]", namespaces={"o": "urn:o"})
            xml = '<c xmlns="urn:o"><r/><r id="a">one<b/>two</r>tail<r id="b"/></c>'
            rows = db.execute(
                """
                SELECT document_id, node_id, parent_id, name, value,
                       namespace_declarations['']
                FROM krang_rows(?, 'xml') ORDER BY document_id, node_id
            """,
                [xml],
            ).fetchall()
            self.assertEqual(
                rows,
                [
                    (1, 0, None, None, None, None),
                    (1, 1, 0, "r", None, "urn:o"),
                    (1, 2, 1, "id", "a", None),
                    (1, 3, 1, None, "one", None),
                    (1, 4, 1, "b", None, None),
                    (1, 5, 1, None, "two", None),
                    (2, 0, None, None, None, None),
                    (2, 1, 0, "r", None, "urn:o"),
                    (2, 2, 1, "id", "b", None),
                ],
            )

    def test_per_call_selection_overrides_defaults_without_mutating_them(self):
        with duckdb.connect() as db:
            register_udf(db, documents="//x:a", namespaces={"x": "urn:a", "f": "urn:f"})
            xml = '<f xmlns="urn:f"><a xmlns="urn:a"/><b xmlns="urn:b"/></f>'
            rows = db.execute(
                """
                SELECT krang(?, 'xml', documents := '/f:f/x:b',
                             namespaces := map {'x': 'urn:b'})[2].name,
                       krang(?, 'xml', documents := '/f:f/x:a')[2].name,
                       krang(?, 'xml')[2].name
                """,
                [xml, xml, xml],
            ).fetchall()
            self.assertEqual(rows, [("b", "a", "a")])

    def test_preserve_whitespace_applies_to_embedded_xml_not_json_strings(self):
        rule = Rule((Step("child", "string", None, None),), "xml")
        xml = "<r>\n  <a/>\n</r>"
        for preserve, expected in [(False, [xml]), (True, [xml, "\n  ", "\n"])]:
            with duckdb.connect() as db:
                register_udf(db, embedded=[rule], preserve_whitespace=preserve)
                rows = db.execute(
                    "SELECT value FROM krang_rows(?, 'json') "
                    "WHERE value IS NOT NULL ORDER BY node_id",
                    [json.dumps(xml)],
                ).fetchall()
                self.assertEqual([value for (value,) in rows], expected)

    def test_jsonpath_preserves_occurrences_and_resets_embedding_rules(self):
        rule = Rule(
            (
                Step("child", "object", None, None),
                Step("member", "string", "raw", None),
            ),
            "json",
        )
        with duckdb.connect() as db:
            register_udf(db, embedded=[rule])
            data = '{"r":[{"n":-0,"n":2.000,"raw":"1"}],"r":[{"raw":"false"},null]}'
            rows = db.execute(
                """
                SELECT document_id, node_id, kind, value
                FROM krang_rows(?, 'auto', documents := '$.r[*]')
                WHERE kind IN ('number','boolean','null') ORDER BY document_id, node_id
            """,
                [data],
            ).fetchall()
            self.assertEqual(
                rows,
                [
                    (1, 2, "number", "-0"),
                    (1, 3, "number", "2.000"),
                    (1, 6, "number", "1"),
                    (2, 4, "boolean", "false"),
                    (3, 1, "null", None),
                ],
            )

    def test_xpath_html_matches_html5_tree_without_reparsing_fragment(self):
        with duckdb.connect() as db:
            register_udf(db)
            data = "<main><p class=hit>first<br>line<p>skip<p class=hit>last"
            rows = db.execute(
                """
                SELECT document_id, name, value
                FROM krang_rows(?, 'html', documents := '//main/p[@class="hit"]')
                WHERE kind IN ('element', 'text') ORDER BY document_id, node_id
            """,
                [data],
            ).fetchall()
            self.assertEqual(
                rows,
                [
                    (1, "p", None),
                    (1, None, "first"),
                    (1, "br", None),
                    (1, None, "line"),
                    (2, "p", None),
                    (2, None, "last"),
                ],
            )


class TestPipeline(unittest.TestCase):
    def test_selectors_on_stdin(self):
        result = cli(
            "--documents",
            "$.items[?@.n >= 2].n",
            data=b'{"items":[{"n":1},{"n":2.00},{"n":3}]}',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [json.loads(s, parse_float=str) for s in result.stdout.splitlines()]
        self.assertEqual(
            [(r["document_id"], r["value"]) for r in rows],
            [(1, None), (1, "2.00"), (2, None), (2, 3)],
        )
        result = cli(
            "-t",
            "tree",
            "--documents",
            "//o:r",
            "--namespace",
            "o=urn:r",
            data=b'<c xmlns="urn:r"><r/><r/></c>',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count(b"0 document ["), 2)

    def test_quoted_path_and_parquet_to_duckdb(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "it's a file.xml"
            path.write_text('<c><r id="1"/><r id="2"/></c>')
            parquet = path.with_suffix(".parquet")
            result = cli(path, "--documents", "/c/r", "-o", parquet)
            self.assertEqual(result.returncode, 0, result.stderr)
            target = path.with_suffix(".duckdb")
            quoted = str(parquet).replace("'", "''")
            sql = f"SELECT document_id, value AS document FROM read_parquet('{quoted}') WHERE name='id'"
            result = cli("--sql", sql, "-o", target)
            self.assertEqual(result.returncode, 0, result.stderr)
            with duckdb.connect(str(target), read_only=True) as db:
                self.assertEqual(
                    db.execute("SHOW TABLES").fetchall(),
                    [("nodes",), ("pathways",), ("variants",)],
                )
                rows = db.execute(
                    "SELECT document_id, node_id, number_token FROM nodes WHERE node_id=1 ORDER BY document_id"
                ).fetchall()
                self.assertEqual(rows, [(1, 1, "1"), (2, 1, "2")])

    def test_read_only_database_input_and_sql_ids(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.duckdb"
            with duckdb.connect(str(source)) as db:
                db.execute(
                    "CREATE TABLE records AS FROM (VALUES ('a','<a/>'),('b','<b/>')) t(id, payload)"
                )
            result = cli(
                source,
                "--sql",
                "SELECT id AS document_id, payload AS document FROM src.records ORDER BY id",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = [json.loads(s) for s in result.stdout.splitlines()]
            self.assertEqual(
                [(r["document_id"], r["name"]) for r in rows if r["node_id"]],
                [("a", "a"), ("b", "b")],
            )

    def test_errors_do_not_publish_or_overwrite(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.parquet"
            target.write_bytes(b"previous")
            for args, data in [
                (["--documents", "$.no"], b"{}"),
                (["--documents", "$["], b"{}"),
                (["--documents", "//a/@id"], b'<a id="b"/>'),
                (["--documents", "//a"], b"<c><a/></bad>"),
                (
                    ["--sql", "SELECT * FROM (VALUES ('<a/>'),('<bad>')) t(document)"],
                    b"",
                ),
                (["--sql", "SELECT 1"], b""),
            ]:
                with self.subTest(args=args):
                    result = cli(*args, "-o", target, data=data)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn(b"Traceback", result.stderr)
                    self.assertEqual(target.read_bytes(), b"previous")
