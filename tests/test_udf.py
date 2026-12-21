import unittest

import duckdb

from krang import register_udf
from krang._shred import iter_nodes


class TestUDF(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(duckdb.connect())
        register_udf(self.db)

    def test_xml_matches_shred_including_namespace_maps(self):
        for xml in (
            '<r xmlns="urn:r" xmlns:p="urn:p">a<p:c p:id="x"/>b</r>',
            '<r xmlns:key="urn:key" xmlns:value="urn:value"/>',
        ):
            result = self.db.execute("SELECT krang(?, 'xml')", [xml]).fetchall()
            self.assertEqual(result, [([n.to_dict() for n in iter_nodes(xml)],)])

    def test_unnest_keeps_source_keys_and_exact_tokens(self):
        rows = self.db.execute("""
            WITH docs(id, payload, fmt) AS (VALUES
                (1, '<x>Cats</x>', 'xml'),
                (2, '{"x":-0,"x":1.2300e+400,"x":false}', 'json')
            ), nodes AS (
                SELECT id, unnest(krang(payload, fmt), recursive := true) FROM docs
            )
            SELECT id, node_id, kind, name, value, number_token
            FROM nodes ORDER BY id, node_id
        """).fetchall()
        self.assertEqual(
            rows,
            [
                (1, 0, "document", None, None, None),
                (1, 1, "element", "x", None, None),
                (1, 2, "text", None, "Cats", None),
                (2, 0, "document", None, None, None),
                (2, 1, "object", None, None, None),
                (2, 2, "number", "x", "-0", "-0"),
                (2, 3, "number", "x", "1.2300e+400", "1.2300e+400"),
                (2, 4, "boolean", "x", "false", None),
            ],
        )

    def test_insert_from_table_keeps_keys_even_for_identical_payloads(self):
        self.db.execute("""
            CREATE TABLE records AS FROM (VALUES
                ('a', 1, '<r>cats</r>', 'xml'),
                ('a', 2, '<r>cats</r>', 'xml'),
                ('b', 1, '{"x":-0,"x":1.2300}', 'json'),
                ('b', 2, 'null', 'json'),
                ('b', 3, NULL, 'json')
            ) AS d(source, record_id, payload, fmt)
        """)
        self.db.execute("""
            CREATE TABLE nodes AS
            SELECT source, record_id, unnest(krang(payload, fmt), recursive := true)
            FROM records LIMIT 0
        """)
        self.db.execute("""
            INSERT INTO nodes BY NAME
            SELECT d.source, d.record_id, n.*
            FROM records AS d
            CROSS JOIN LATERAL krang_rows(d.payload, d.fmt) AS n
        """)
        rows = self.db.execute("""
            SELECT source, record_id, list(value ORDER BY node_id)
            FROM nodes GROUP BY source, record_id ORDER BY source, record_id
        """).fetchall()
        self.assertEqual(
            rows,
            [
                ("a", 1, [None, None, "cats"]),
                ("a", 2, [None, None, "cats"]),
                ("b", 1, [None, None, "-0", "1.2300"]),
                ("b", 2, [None, None]),
            ],
        )

    def test_sql_null_is_not_json_null(self):
        rows = self.db.execute("""
            SELECT krang(NULL, 'json'), krang('true', NULL), krang('null', 'json')[2].kind
        """).fetchall()
        self.assertEqual(rows, [(None, None, "null")])

    def test_late_parse_error_fails_query(self):
        with self.assertRaisesRegex(duckdb.Error, "invalid XML"):
            self.db.execute(
                "SELECT krang(?, 'xml')", ["<x><y/>" + " " * 70_000 + "</bad>"]
            ).fetchall()
