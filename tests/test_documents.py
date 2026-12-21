import csv
import io
import json
import unittest
from dataclasses import replace
from importlib.util import find_spec
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from krang import Node, Rule, ShredError, Step, shred, with_paths
from tests.test_cli import cli


def documents(nodes):
    return [list(group) for _, group in groupby(nodes, key=lambda n: n.document_id)]


class TestDocuments(unittest.TestCase):
    def assert_documents(self, nodes, *expected):
        self.assertEqual(
            documents(nodes),
            [
                [replace(n, document_id=i) for n in shred(data)]
                for i, data in enumerate(expected, 1)
            ],
        )

    def test_default_and_explicit_single_document(self):
        for data, selector in [("[1,2]", "$"), ("<a><b/></a>", "/a")]:
            original = list(shred(data))
            self.assertTrue(all(n.document_id == 1 for n in original))
            self.assertEqual(list(shred(data, documents=selector)), original)

    def test_xml_streaming_and_xpath_agree(self):
        data = (
            '<?xml version="1.0"?><!--before--><c xmlns:q="urn:outer">'
            '<g xmlns:q="urn:inner">\n<r q:a="v">one<b/>two<!--x--><?pi y?></r>'
            "tail<other><r/></other><r/></g><g><r>last</r></g></c>"
        )
        for selector in ("/c/g/r", "/c/*/r", "/c/g/r[true()]"):
            with self.subTest(selector=selector):
                self.assert_documents(
                    shred(io.BytesIO(data.encode()), documents=selector),
                    '<r xmlns:q="urn:inner" q:a="v">one<b/>two<!--x--><?pi y?></r>',
                    '<r xmlns:q="urn:inner"/>',
                    '<r xmlns:q="urn:outer">last</r>',
                )

    def test_xpath_namespaces_predicates_and_nested_matches(self):
        data = '<c xmlns:m="urn:m"><m:r id="a"><m:r>child</m:r></m:r><r/></c>'
        self.assert_documents(
            shred(data, documents="//m:r"),
            '<m:r xmlns:m="urn:m" id="a"><m:r>child</m:r></m:r>',
            '<m:r xmlns:m="urn:m">child</m:r>',
        )
        self.assert_documents(
            shred(data, documents='/c/m:r[@id="a"]/m:r[text()="child"]'),
            '<m:r xmlns:m="urn:m">child</m:r>',
        )

    def test_xml_absolute_path_yields_before_eof_but_checks_end(self):
        data = b"<c><r/>" + b" " * 150_000 + b"</wrong>"
        stream = io.BytesIO(data)
        nodes = shred(stream, documents="/c/r")
        self.assertEqual(next(nodes).kind, "document")
        self.assertLess(stream.tell(), len(data))
        with self.assertRaisesRegex(ShredError, "XML"):
            list(nodes)
        self.assertFalse(stream.closed)

    def test_jsonpath_occurrences_exact_numbers_and_scalars(self):
        item = '{"x":-0,"x":1.2300e+400,"huge":' + "9" * 5000 + "}"
        data = '{"r":[' + item + ',null,false],"r":[[],{},"a"]}'
        for selector in ("$.r[*]", "$.*[*]"):
            self.assert_documents(
                shred(data.encode(), documents=selector),
                item,
                "null",
                "false",
                "[]",
                "{}",
                '"a"',
            )
        self.assert_documents(shred(item, documents="$.x"), "-0", "1.2300e+400")

    def test_jsonpath_filter_and_match_order(self):
        data = '[{"a":1},{"a":2.00},{"a":3}]'
        self.assert_documents(shred(data, documents="$[?(@.a >= 2)].a"), "2.00", "3")
        self.assert_documents(shred(data, documents="$[2,0,2].a"), "3", "1", "3")

    @unittest.skipUnless(find_spec("html5lib"), "requires krang[html]")
    def test_css_matches_recovered_html_not_a_new_html_envelope(self):
        source = b'<main><p class="a b">A &amp; B<br>tail<p>skip<p class=b>last'
        selector = "body > main > p.b"
        nodes = list(shred(source, format="html", documents=selector))
        first, second = documents(nodes)
        self.assertEqual(
            [n.name for n in first], [None, "p", "class", None, "br", None]
        )
        self.assertEqual([n.value for n in first[3:]], ["A & B", None, "tail"])
        self.assertEqual(second[1].namespace, "http://www.w3.org/1999/xhtml")
        self.assertEqual(second[-1].value, "last")
        result = cli("-f", "html", "--documents", selector, data=source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [json.loads(s) for s in result.stdout.splitlines()],
            [n.to_dict() for n in nodes],
        )
        with self.assertRaisesRegex(ShredError, "CSS"):
            list(shred(source, format="html", documents="["))

    def test_paths_and_embeddings_restart_at_each_document(self):
        rule = Rule((Step("child", "string", None, None),), "json")
        nodes = shred('["1","2"]', documents="$[*]", embedded=[rule])
        pairs = list(with_paths(nodes))
        self.assertEqual([n.document_id for n, _ in pairs], [1] * 4 + [2] * 4)
        self.assertEqual(
            [path for _, path in pairs[:4]], [path for _, path in pairs[4:]]
        )
        for node, path in pairs[::4]:
            self.assertEqual(
                node,
                Node(0, None, None, None, 0, "document", document_id=node.document_id),
            )
            self.assertEqual(path, ())
        self.assertEqual([n.node_id for n, _ in pairs], [0, 1, 2, 3] * 2)
        self.assertEqual([n.value for n, _ in pairs[3::4]], [1, 2])

    def test_invalid_selectors_no_matches_and_unsupported_inputs(self):
        for data, selector, message in [
            ("<a/>", "//b", "no documents"),
            ("<a/>", "//[", "XPath"),
            ("<a/>", "count(//a)", "elements"),
            ('<a x="v"/>', "//@x", "elements"),
            ("[]", "$[*]", "no documents"),
            ("[]", "$[", "JSONPath"),
            ("[]", " ", "empty"),
        ]:
            with (
                self.subTest(selector=selector),
                self.assertRaisesRegex(ShredError, message),
            ):
                list(shred(data, documents=selector))
        with self.assertRaisesRegex(ShredError, "XML, JSON or HTML"):
            list(shred("a,b", format="csv", documents="$[*]"))


class TestDocumentsCLI(unittest.TestCase):
    def test_tree_and_delimited_outputs(self):
        data = b"<c><r/><r/></c>"
        result = cli("--documents", "/c/r", "--tree", data=data)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            b"0 document [1]\n  1 element r\n0 document [2]\n  1 element r\n",
        )
        for fmt, delimiter in [("csv", ","), ("tsv", "\t")]:
            result = cli("--documents", "/c/r", "-t", fmt, data=data)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = csv.DictReader(
                io.StringIO(result.stdout.decode()), delimiter=delimiter
            )
            self.assertEqual([r["document_id"] for r in rows], ["1", "1", "2", "2"])

    def test_duckdb_and_parquet(self):
        with TemporaryDirectory() as tmp:
            for fmt in ("duckdb", "parquet"):
                if fmt == "parquet" and not find_spec("pyarrow"):
                    continue
                path = Path(tmp) / f"nodes.{fmt}"
                result = cli("--documents", "$.r[*]", "-o", path, data=b'{"r":[1,2]}')
                self.assertEqual(result.returncode, 0, result.stderr)
                with duckdb.connect(str(path) if fmt == "duckdb" else ":memory:") as db:
                    if fmt == "parquet":
                        db.read_parquet(str(path)).create_view("nodes")
                    rows = db.execute("""
                        SELECT d.document_id, child.value FROM nodes d
                        JOIN nodes child ON child.document_id = d.document_id
                            AND child.parent_id = d.node_id
                        WHERE d.kind = 'document' ORDER BY d.document_id
                    """).fetchall()
                    self.assertEqual(rows, [(1, "1"), (2, "2")])

    def test_no_match_or_late_failure_does_not_replace_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.jsonl"
            path.write_bytes(b"previous")
            for source in (b"<c/>", b"<c><r/>" + b" " * 150_000 + b"</bad>"):
                result = cli("--documents", "/c/r", "-o", path, data=source)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(b"Traceback", result.stderr)
                self.assertEqual(path.read_bytes(), b"previous")
