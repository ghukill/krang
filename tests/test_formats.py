import io
import json
import unittest
from importlib.util import find_spec
from unittest.mock import patch

from krang import Format, ShredError, shred
from krang.parse import iter_nodes
from tests.test_cli import cli


class TestFormats(unittest.TestCase):
    def test_csv_rows_match_json_objects_including_duplicate_and_blank_names(self):
        data = '\ufeffid,id,, a.b \r\n007,,"one,two",3\r\n\r\n last \r\n'
        expected = '[{"id":"007","id":"","":"one,two"," a.b ":"3"},{},{"id":" last "}]'
        self.assertEqual(
            list(iter_nodes(data, format="csv")), list(iter_nodes(expected))
        )
        for source in ("", "id,id,notes\n"):
            self.assertEqual(
                list(iter_nodes(source, format="csv")), list(iter_nodes("[]"))
            )

    def test_extra_cells_are_positional_not_empty_named_members(self):
        nodes = iter_nodes("a,\n1,2,3", format="csv")
        self.assertEqual(
            [
                (n.relationship, n.position, n.name, n.value)
                for n in nodes
                if n.kind == "string"
            ],
            [("member", 1, "a", "1"), ("member", 2, "", "2"), ("item", 3, None, "3")],
        )

    def test_no_header_keeps_the_first_row_in_csv_and_tsv(self):
        order = "document_id, node_id"
        expected = shred('[["id","value"],["1","007"]]').order(order).fetchall()
        for fmt, sep in (("csv", ","), ("tsv", "\t")):
            data = f"id{sep}value\n1{sep}007\n"
            nodes = shred(data, format=fmt, header=False)
            self.assertEqual(nodes.order(order).fetchall(), expected)
            result = cli("-f", fmt, "--no-header", data=data.encode())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                [json.loads(row) for row in result.stdout.splitlines()],
                nodes.project("* EXCLUDE (variant_id)").order(order).to_dicts(),
            )

    def test_headerless_csv_is_positional_and_lossless_for_cell_values(self):
        source = io.BytesIO(
            b'\xef\xbb\xbfid,id,notes\r\n007,,"a\r\nb"\r\n\r\n last \r\n'
        )
        nodes = list(iter_nodes(source, format="csv", header=False))
        self.assertFalse(source.closed)
        rows = [n for n in nodes if n.parent_id == 1]
        self.assertEqual([r.position for r in rows], [1, 2, 3, 4])
        self.assertEqual(
            [[n.value for n in nodes if n.parent_id == r.node_id] for r in rows],
            [["id", "id", "notes"], ["007", "", "a\r\nb"], [], [" last "]],
        )
        self.assertTrue(all(n.kind in ("array", "string") for n in nodes[1:]))
        for invalid in (b'good\n"unfinished', b"\xff"):
            with self.assertRaises(ShredError):
                list(iter_nodes(invalid, format="csv"))

    def test_tsv_preserves_tabs_and_quoted_multiline_fields(self):
        source = 'a\tb\t\r\n"a\tb"\t"c\r\nd"\t,e'
        cells = [
            (n.name, n.value)
            for n in iter_nodes(source, format="tsv")
            if n.kind == "string"
        ]
        self.assertEqual(cells, [("a", "a\tb"), ("b", "c\r\nd"), ("", ",e")])
        with self.assertRaisesRegex(ShredError, "TSV"):
            list(iter_nodes('"unfinished', format="tsv"))

    def test_optional_parsers_report_install_hint(self):
        with patch.dict("sys.modules", {"yaml": None, "tomlkit": None}):
            for fmt in ("yaml", "toml"):
                with (
                    self.subTest(fmt=fmt),
                    self.assertRaisesRegex(ImportError, rf"krang\[{fmt}\]"),
                ):
                    list(iter_nodes("example", format=fmt))

    def test_cli_matches_api(self):
        cases: list[tuple[Format, str | None, bytes]] = [
            ("csv", None, b'one,two\n"a,b",\n'),
            ("tsv", None, b'one\ttwo\n"a\tb"\t\n'),
            ("html", "html5lib", b"<p>hello<br>there"),
            ("yaml", "yaml", b"name: &a one\nname: *a"),
            ("toml", "tomlkit", b"[things]\nx=0xFE"),
        ]
        for fmt, package, data in cases:
            if package and not find_spec(package):
                continue
            with self.subTest(fmt=fmt):
                result = cli("-f", fmt, data=data)
                self.assertEqual(result.returncode, 0, result.stderr)
                nodes = shred(data, format=fmt).project("* EXCLUDE (variant_id)")
                self.assertEqual(
                    [json.loads(row) for row in result.stdout.splitlines()],
                    nodes.order("node_id").to_dicts(),
                )

    def test_html5_tree_not_xml(self):
        html = (
            '<!DOCTYPE html SYSTEM "unused"><!--before--><p>a &amp; b<br>after'
            '<gcse:search></gcse:search><svg xmlns:xlink="http://www.w3.org/1999/xlink">'
            '<use xlink:href="#a"/></svg>'
        )
        nodes = list(iter_nodes(html, format="html"))
        self.assertEqual(
            [n.name for n in nodes if n.kind == "element"],
            ["html", "head", "body", "p", "br", "gcse:search", "svg", "use"],
        )
        self.assertEqual(
            (nodes[1].kind, nodes[2].name, nodes[2].value),
            ("doctype", "systemId", "unused"),
        )
        self.assertEqual((nodes[3].kind, nodes[3].value), ("comment", "before"))
        self.assertEqual(
            [n.value for n in nodes if n.kind == "text"], ["a & b", "after"]
        )
        self.assertEqual(nodes[4].namespace, "http://www.w3.org/1999/xhtml")
        self.assertEqual(nodes[-2].namespace, "http://www.w3.org/2000/svg")
        self.assertEqual(
            nodes[-3].namespace_declarations, {"xlink": nodes[-1].namespace}
        )
        self.assertEqual((nodes[-1].prefix, nodes[-1].name), ("xlink", "href"))
        self.assertEqual(
            list(iter_nodes("<!doctype>", format="html"))[1].kind, "doctype"
        )
        with self.assertRaises(ShredError):
            list(iter_nodes(html))  # Still XML by default, never HTML recovery.

    @unittest.skipUnless(find_spec("yaml"), "requires krang[yaml]")
    def test_yaml_events_not_constructed_objects(self):
        nodes = list(
            iter_nodes(
                'key: &a [yes, *a]\nkey: !!str "007"\n? [a, b]\n: !custom other',
                format="yaml",
            )
        )
        pairs = [n for n in nodes if n.kind == "pair"]
        self.assertEqual([n.position for n in pairs], [1, 2, 3])
        for pair in pairs:
            self.assertEqual(
                [
                    (n.relationship, n.position)
                    for n in nodes
                    if n.parent_id == pair.node_id
                ],
                [("key", 1), ("value", 1)],
            )
        self.assertEqual(
            [n.value for n in nodes if n.relationship == "key"], ["key", "key", None]
        )
        self.assertEqual([n.value for n in nodes if n.kind == "alias"], ["a"])
        self.assertEqual([n.value for n in nodes if n.name == "anchor"], ["a"])
        self.assertEqual(
            [n.value for n in nodes if n.name == "tag"],
            ["tag:yaml.org,2002:str", "!custom"],
        )
        self.assertEqual(
            [n.value for n in nodes if n.kind == "scalar"],
            ["key", "yes", "key", "007", "a", "b", "other"],
        )
        for bad in ("", "a: [", "a: b\n---\nc: d"):
            with self.assertRaises(ShredError):
                list(iter_nodes(bad, format="yaml"))

    @unittest.skipUnless(find_spec("tomlkit"), "requires krang[toml]")
    def test_toml_literals_and_table_occurrences(self):
        data = (
            'a.x = 0xFF\n"a.x" = 1.20\na.y = 1_000\n'
            "[[t]]\nat = 2020-12-20T00:00:00.123456789Z\n"
            '[[t]]\nitems = [true, nan, {k="v"}, 12:00:00, 2020-12-20]\n'
        )
        nodes = list(iter_nodes(data, format="toml"))
        self.assertEqual(
            [n.name for n in nodes if n.parent_id == 1], ["a", "a.x", "a", "t"]
        )
        self.assertEqual(
            [(n.kind, n.value) for n in nodes if n.kind.startswith("toml-")],
            [
                ("toml-integer", "0xFF"),
                ("toml-float", "1.20"),
                ("toml-integer", "1_000"),
                ("toml-datetime", "2020-12-20T00:00:00.123456789Z"),
                ("toml-float", "nan"),
                ("toml-time", "12:00:00"),
                ("toml-date", "2020-12-20"),
            ],
        )
        self.assertEqual([n.value for n in nodes if n.kind == "boolean"], [True])
        for n in nodes:
            self.assertEqual(json.loads(n.to_json()), n.to_dict())
        with self.assertRaises(ShredError):
            list(iter_nodes("x=1\nx=2", format="toml"))
