import json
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

    def test_awkward_text_survives_the_trip_to_duckdb(self):
        text = '\0 "quoted" \\ \n 猫 😀'
        document = json.dumps({text: text, "": "", "n": 1.50}) + " "
        rows = self.db.execute(
            "SELECT name, value, number_token FROM krang_rows(?, 'json') WHERE depth = 2",
            [document.replace("1.5", "1.50")],
        ).fetchall()
        self.assertEqual(
            rows, [(text, text, None), ("", "", None), ("n", "1.50", "1.50")]
        )
        with self.assertRaisesRegex(duckdb.Error, "surrogate"):
            self.db.execute("SELECT krang(?, 'json')", ['"\\ud800"'])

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

    def test_selection_from_blob_rebases_matches_and_preserves_inherited_bindings(self):
        xml = (
            '<feed xmlns="urn:feed" xmlns:x="urn:other"><items>'
            "<item>one<b/>two</item>tail<item/><x:item/></items></feed>"
        ).encode("utf-16")
        rows = self.db.execute(
            """
            SELECT document_id, node_id, parent_id, name, value, namespace_declarations
            FROM krang_rows(?, 'auto', documents := '/f:feed/f:items/f:item',
                            namespaces := map {'f': 'urn:feed'})
            ORDER BY document_id, node_id
            """,
            [xml],
        ).fetchall()
        ns = {"": "urn:feed", "x": "urn:other"}
        self.assertEqual(
            rows,
            [
                (1, 0, None, None, None, None),
                (1, 1, 0, "item", None, ns),
                (1, 2, 1, None, "one", None),
                (1, 3, 1, "b", None, None),
                (1, 4, 1, None, "two", None),
                (2, 0, None, None, None, None),
                (2, 1, 0, "item", None, ns),
            ],
        )
        self.db.execute("FROM krang_rows(?, 'xml')", [xml])
        self.assertNotIn("document_id", [col[0] for col in self.db.description])

    def test_scalar_and_table_selection_per_input(self):
        self.db.execute("""
            CREATE TABLE docs AS FROM (VALUES
                (1, '{"x":-0,"x":2.000}', '$.x'),
                (2, '[null]', '$[*]'),
                (3, NULL, '$[*]')
            ) d(id, payload, selector)
        """)
        for query in (
            "SELECT id, unnest(krang(payload, 'json', documents := selector), recursive := true) FROM docs",
            "SELECT id, n.* FROM docs, krang_rows(payload, 'json', documents := selector) n",
        ):
            with self.subTest(query=query):
                rows = self.db.execute(f"""
                    SELECT id, document_id, kind, number_token FROM ({query})
                    WHERE node_id = 1 ORDER BY id, document_id
                """).fetchall()
                self.assertEqual(
                    rows,
                    [
                        (1, 1, "number", "-0"),
                        (1, 2, "number", "2.000"),
                        (2, 1, "null", None),
                    ],
                )

    def test_selection_errors_and_nulls(self):
        for statement, reason in [
            ("krang('[]', 'json', documents := ' ')", "empty"),
            ("krang('[]', 'json', documents := '$[*]')", "no documents"),
            ("krang('<a/>', 'xml', documents := '//[')", "XPath"),
            (
                "krang('<a/>', 'xml', documents := '/a', namespaces := map {'p': ''})",
                "namespace",
            ),
        ]:
            with (
                self.subTest(statement=statement),
                self.assertRaisesRegex(duckdb.Error, reason),
            ):
                self.db.execute("SELECT " + statement).fetchall()
        self.assertEqual(
            self.db.execute("""
            SELECT krang(NULL, 'json', documents := '$'),
                   krang('[]', 'json', documents := NULL)
        """).fetchall(),
            [(None, None)],
        )
        with self.assertRaises(duckdb.BinderException):
            self.db.execute(
                "FROM krang_rows('<a/>', 'xml', namespaces := map {'x': 'urn:x'})"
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
