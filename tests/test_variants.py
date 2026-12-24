import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from krang import Rule, Step, register_udf, shred
from tests.test_cli import cli

EXAMPLE = '<a><b id="foo" type="food">Foo</b><b type="food" id="bar">Bar</b></a>'


def query(nodes, sql):
    return nodes.query("n", sql).fetchall()


class TestVariants(unittest.TestCase):
    def test_repeats_share_a_pathway_and_attributes_split_variants(self):
        nodes = shred(EXAMPLE)
        self.assertEqual(
            query(nodes, "SELECT path FROM pathways ORDER BY path"), [("a",), ("a/b",)]
        )
        joined = """
            FROM n JOIN variants v USING (variant_id) JOIN pathways p USING (pathway_id)
            WHERE p.path = 'a/b' AND n.kind = 'text'
        """
        self.assertEqual(
            query(
                nodes,
                f"SELECT n.value, [(a.step, a.name, a.value) FOR a IN v.attributes] {joined} ORDER BY n.node_id",
            ),
            [
                ("Foo", [(2, "id", "foo"), (2, "type", "food")]),
                ("Bar", [(2, "id", "bar"), (2, "type", "food")]),
            ],
        )
        self.assertEqual(
            query(
                nodes,
                f"SELECT list(n.value ORDER BY n.node_id) {joined} "
                "GROUP BY [a FOR a IN v.attributes IF a.name <> 'id']",
            ),
            [(["Foo", "Bar"],)],
        )

    def test_skipped_attributes_stay_in_nodes(self):
        whole = shred(EXAMPLE)
        for skip in ("id", ["id", "missing"]):
            with self.subTest(skip=skip):
                nodes = shred(EXAMPLE, variant_skip_attribute=skip)
                self.assertEqual(
                    nodes.project("* EXCLUDE (variant_id)").fetchall(),
                    whole.project("* EXCLUDE (variant_id)").fetchall(),
                )
                self.assertEqual(
                    query(
                        nodes,
                        "SELECT len(attributes) FROM variants ORDER BY ALL",
                    ),
                    [(0,), (1,)],
                )
                self.assertEqual(
                    query(nodes, "SELECT pathway_id FROM pathways ORDER BY ALL"),
                    query(whole, "SELECT pathway_id FROM pathways ORDER BY ALL"),
                )
        # names are case-sensitive
        self.assertEqual(
            query(
                shred(EXAMPLE, variant_skip_attribute="ID"),
                "SELECT count(*) FROM variants",
            ),
            [(3,)],
        )
        for bad in ("", ["id", ""]):
            with self.assertRaises(ValueError):
                shred(EXAMPLE, variant_skip_attribute=bad)

    def test_ids_are_stable_across_versions(self):
        # stored nodes refer to these, so a change here is a breaking change
        nodes = shred(EXAMPLE)
        self.assertEqual(
            query(
                nodes, "SELECT path, pathway_id::VARCHAR FROM pathways ORDER BY path"
            ),
            [("a", "6600446539128893771"), ("a/b", "2257585757883668318")],
        )
        self.assertEqual(
            query(
                nodes,
                "SELECT DISTINCT variant_id::VARCHAR FROM n ORDER BY 1 NULLS LAST",
            ),
            [
                ("11357273670006986014",),
                ("14244339172841418703",),
                ("9022161876592623302",),
                (None,),
            ],
        )

    def test_ids_do_not_depend_on_the_document(self):
        ids = "SELECT variant_id FROM n WHERE value IN ('Bar', 'Again')"
        other = '<a><c id="1"/>text<b type="food" id="bar">Again</b></a>'
        self.assertEqual(query(shred(EXAMPLE), ids), query(shred(other), ids))

    def test_kind_and_namespace_are_part_of_the_structure(self):
        paths = "SELECT path, count(DISTINCT pathway_id) FROM pathways GROUP BY path"
        nodes = shred('<r><x/><x xmlns="urn:x"/><y/><!--c--><?p i?></r>')
        self.assertEqual(
            sorted(query(nodes, paths)),
            [("r", 1), ("r/#comment", 1), ("r/p", 1), ("r/x", 2), ("r/y", 1)],
        )
        html = shred("<!doctype html><p>", format="html")
        self.assertIn(("html", 2), query(html, paths))

    def test_attributes_with_one_local_name_keep_their_namespaces(self):
        nodes = shred('<r xmlns:p="urn:p" p:id="1" id="2"/>')
        self.assertEqual(
            query(
                nodes,
                "SELECT [(a.name, a.namespace, a.value) FOR a IN attributes] FROM variants",
            ),
            [([("id", None, "2"), ("id", "urn:p", "1")],)],
        )

    def test_json_has_one_variant_per_pathway(self):
        nodes = shred('{"a/b":[{"tag":"245"},{"tag":"650"}],"a":{"b":null}}')
        self.assertEqual(
            query(
                nodes,
                "SELECT path, len(steps), attributes FROM variants "
                "JOIN pathways USING (pathway_id) ORDER BY ALL",
            ),
            [
                ("#object", 1, []),
                ("#object/a", 2, []),
                ("#object/a/b", 2, []),
                ("#object/a/b", 3, []),
                ("#object/a/b/[]", 3, []),
                ("#object/a/b/[]/tag", 4, []),
            ],
        )

    def test_csv_header_names_define_pathways(self):
        nodes = shred("goober_value,tronic_value\n42,horse\n101,fish", format="csv")
        self.assertEqual(
            query(
                nodes,
                "SELECT value FROM n JOIN variants USING (variant_id) "
                "JOIN pathways USING (pathway_id) "
                "WHERE path = '#object/goober_value' ORDER BY document_id",
            ),
            [("42",), ("101",)],
        )

    def test_only_the_document_root_has_no_variant(self):
        for data, format, count in (
            ("<a b='1'>x<c/>y<!--z--></a>", "xml", 1),
            ("<!doctype html><p class=x>a<br>b", "html", 1),
            ('[1,{"a":null}]', "json", 2),
            ("a,b\n1,2\n", "csv", 1),
        ):
            with self.subTest(format=format):
                self.assertEqual(
                    query(
                        shred(data, format=format),
                        "SELECT node_id FROM n LEFT JOIN variants USING (variant_id) "
                        "WHERE pathway_id IS NULL",
                    ),
                    [(0,)] * count,
                )

    def test_embedded_documents_continue_the_lineage(self):
        # the embedded nodes sit between two attributes of the same element
        path = (
            Step("child", "element", "r", None),
            Step("attribute", "attribute", "data", None),
        )
        nodes = shred(
            '<r data="&lt;p class=&quot;x&quot;>hi&lt;/p>" kind="k"/>',
            embedded=[Rule(path, "xml")],
        )
        self.assertEqual(
            query(
                nodes,
                "SELECT path, [(a.step, a.name) FOR a IN attributes] FROM n "
                "JOIN variants USING (variant_id) JOIN pathways USING (pathway_id) "
                "WHERE value = 'hi'",
            ),
            [("r/@data/#document/p", [(1, "data"), (1, "kind"), (4, "class")])],
        )


class TestLayers(unittest.TestCase):
    def test_sql_layers_from_one_parse(self):
        skipped = []
        with duckdb.connect() as db:
            register_udf(
                db,
                documents="/r/b",
                embedded=[
                    Rule(
                        (
                            Step("child", "element", "b", None),
                            Step("child", "text", None, None),
                        ),
                        "json",
                    )
                ],
                on_skip=lambda *args: skipped.append(args),
                variant_skip_attribute=["id"],
            )
            db.execute(
                """
                CREATE TABLE shreds AS SELECT id, krang_layers(payload, 'xml') AS layers
                FROM (VALUES (1, '<r><b id="1" t="x">?</b><b id="2" t="x"/></r>'),
                             (2, NULL)) docs(id, payload)
                """
            )
            self.assertEqual(len(skipped), 1)
            self.assertEqual(
                db.execute(
                    """
                    SELECT id, document_id, node_id, name, variant_id IS NULL
                    FROM (SELECT id, unnest(layers.nodes, recursive := true) FROM shreds)
                    WHERE kind IN ('document', 'element') ORDER BY ALL
                    """
                ).fetchall(),
                [
                    (1, 1, 0, None, True),
                    (1, 1, 1, "b", False),
                    (1, 2, 0, None, True),
                    (1, 2, 1, "b", False),
                ],
            )
            self.assertEqual(
                db.execute(
                    "SELECT [a.name FOR a IN attributes] FROM "
                    "(SELECT unnest(layers.variants, max_depth := 2) FROM shreds)"
                ).fetchall(),
                [(["t"],)],
            )

    def test_cli_writes_all_three_tables(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.duckdb"
            sql = f"SELECT unnest(['{EXAMPLE}', '{EXAMPLE}']) AS document"
            result = cli("--sql", sql, "--variant-skip-attribute", "id", "-o", path)
            self.assertEqual(result.returncode, 0, result.stderr)
            with duckdb.connect(str(path), read_only=True) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT (SELECT count(*) FROM nodes), "
                        "(SELECT count(*) FROM pathways), (SELECT count(*) FROM variants)"
                    ).fetchall(),
                    [(20, 2, 2)],
                )
        for args in (("-t", "parquet"), ("-t", "jsonl"), ()):
            result = cli(*args, "--variant-skip-attribute", "id", data=b"<a/>")
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"requires DuckDB output, a Parquet folder", result.stderr)


class TestOutline(unittest.TestCase):
    def outline(self, *args, data=EXAMPLE):
        result = cli("--pathways", *args, data=data.encode())
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line.rstrip() for line in result.stdout.decode().splitlines()]

    def test_variants_and_what_each_skip_saves(self):
        self.assertEqual(
            self.outline(),
            [
                "    hits",
                "       1  a",
                '       1    b @id="foo" @type="food"',
                '       1    b @id="bar" @type="food"',
                "",
                "2 pathways, 3 variants",
                "",
                "attribute    values  variants if skipped",
                "@id               2                    2",
                "@type             1                    3",
            ],
        )
        self.assertEqual(
            self.outline("--variant-skip-attribute", "id")[1:4],
            ["       1  a", '       2    b @type="food"', ""],
        )

    def test_skip_several_attributes(self):
        flag = "--variant-skip-attribute"
        for args in (
            (flag, "id,type"),
            (flag, "id, type"),
            (flag, "id", flag, "type"),
            (flag, "id;type", "--variant-skip-delimiter", ";"),
        ):
            with self.subTest(args=args):
                self.assertEqual(
                    self.outline(*args)[1:4], ["       1  a", "       2    b", ""]
                )
        # an HTML attribute name can contain the default delimiter
        self.assertEqual(
            self.outline(
                *("-f", "html", flag, "a,b", "--variant-skip-delimiter", ";"),
                data='<p a,b="1" a="2">',
            )[4],
            '       1      p @a="2"',
        )

    def test_invalid_skips(self):
        flag = "--variant-skip-attribute"
        for args, message in (
            ((flag, ""), b"expects an attribute name"),
            ((flag, "id,,type"), b"expects an attribute name"),
            ((flag, "id,"), b"expects an attribute name"),
            ((flag, "id", "--variant-skip-delimiter", ""), b"nonempty delimiter"),
            (("--variant-skip-delimiter", ";"), b"requires --variant-skip-attribute"),
        ):
            with self.subTest(args=args):
                result = cli("--pathways", *args, data=EXAMPLE.encode())
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)

    def test_repeats_count_documents_once(self):
        self.assertEqual(
            self.outline("--documents", "$[*]", data='[{"x":1,"y":[2,"a"]},{"x":3}]'),
            [
                "    docs      hits",
                "       2         2  object",
                '       2         2    number "x"',
                '       1         1    array "y"',
                "       1         1      number []",
                "       1         1      string []",
                "",
                "5 pathways, 5 variants",
            ],
        )

    def test_namespaces_long_values_and_embedded_parents(self):
        lines = self.outline(
            data=f'<r xmlns="urn:r"><c v="{"é" * 80}"/><c xmlns=""/></r>'
        )
        self.assertEqual(
            lines[1:4],
            [
                '       1  r xmlns="urn:r"',
                f'       1    c @v="{"é" * 60}…"',
                '       1    c xmlns=""',
            ],
        )
        with TemporaryDirectory() as tmp:
            rules = Path(tmp) / "rules.json"
            rules.write_text(
                '[{"path": [["child", "element", "r", null],'
                ' ["attribute", "attribute", "data", null]], "format": "json"}]'
            )
            lines = self.outline("--embedded", rules, data='<r data="[1]"/>')
        self.assertEqual(
            lines[1:6],
            [
                '       1  r @data="[1]"',
                "            attribute data",
                "       1      document [embedded]",
                "       1        array",
                "       1          number []",
            ],
        )
