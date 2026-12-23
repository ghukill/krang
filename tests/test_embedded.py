import base64
import io
import json
import tarfile
import unittest
import zipfile
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import duckdb

from krang import Rule, ShredError, Step, shred, with_paths
from krang.parse import iter_nodes
from tests.test_cli import cli

FIELD = (Step("child", "object", None, None), Step("member", "string", "data", None))


def encoded(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class TestEmbedded(unittest.TestCase):
    def test_repeat_missing_skip_and_preorder(self):
        # The second embedded XML emits a valid-looking prefix across a chunk
        # boundary. Neither the prefix nor its reserved IDs may leak out.
        bad = "<p>" + "x" * 70_000 + "</p>junk"
        source = '{"data":"<a/>","data":"' + bad + '","data":null,"data":"<b/>"}'
        errors = []
        rule = Rule(FIELD, "xml")
        nodes = list(
            iter_nodes(
                source, embedded=[rule], on_skip=lambda i, msg: errors.append((i, msg))
            )
        )
        self.assertEqual(
            [(n.node_id, n.parent_id, n.kind, n.position) for n in nodes],
            [
                (0, None, "document", None),
                (1, 0, "object", 1),
                (2, 1, "string", 1),
                (3, 2, "document", 1),
                (4, 3, "element", 1),
                (5, 1, "string", 2),
                (6, 1, "null", 3),
                (7, 1, "string", 4),
                (8, 7, "document", 1),
                (9, 8, "element", 1),
            ],
        )
        self.assertEqual(nodes[5].value, bad)
        self.assertEqual([i for i, _ in errors], [5])
        self.assertEqual(
            [p for n, p in with_paths(nodes) if n.name == "b"],
            [
                (
                    *FIELD,
                    Step("embedded", "document", None, None),
                    Step("child", "element", "b", None),
                )
            ],
        )
        self.assertEqual(
            list(iter_nodes("{}", embedded=[rule])), list(iter_nodes("{}"))
        )
        with self.assertRaises(ShredError):
            list(iter_nodes("<a/>junk", embedded=[rule]))

    def test_nested_rule_local_paths_and_siblings(self):
        inner = '{"data":"%3Cr%3E+%3C/r%3E","data":"%ZZ","n":-0}'
        value = encoded(inner.encode())
        rule = Rule(FIELD, "json", ("base64",), (Rule(FIELD, "xml", ("url",)),))
        errors = []
        nodes = list(
            iter_nodes(
                json.dumps({"data": value, "after": [1]}),
                embedded=[rule],
                on_skip=lambda i, msg: errors.append(i),
            )
        )
        self.assertEqual(nodes[2].value, value)
        self.assertEqual([n.node_id for n in nodes if n.kind == "document"], [0, 3, 6])
        self.assertEqual(nodes[8].value, "+")
        self.assertEqual(errors, [9])
        self.assertEqual((nodes[10].parent_id, nodes[10].number_token), (4, "-0"))
        self.assertEqual((nodes[11].parent_id, nodes[12].parent_id), (1, 11))
        for i, (node, path) in enumerate(with_paths(nodes)):
            self.assertEqual(node.node_id, i)
            self.assertEqual(len(path), node.depth)
            if node.parent_id is not None:
                self.assertEqual(nodes[node.parent_id].depth + 1, node.depth)

    def test_xml_attribute_matches_namespace_not_prefix(self):
        path = (
            Step("child", "element", "r", "urn:a"),
            Step("attribute", "attribute", "x", None),
        )
        data = '<p:r xmlns:p="urn:a" x="false"><r x="true"/>tail</p:r>'
        nodes = list(iter_nodes(data, embedded=[Rule(path, "json")]))
        self.assertEqual([n.value for n in nodes if n.kind == "boolean"], [False])
        self.assertEqual((nodes[-1].parent_id, nodes[-1].position), (1, 2))

    def test_archive_selection_and_rejection(self):
        for kind in ("zip", "tar"):
            buf = io.BytesIO()
            if kind == "zip":
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    z.writestr("other", b"no")
                    z.writestr("record", b"[true]")
            else:
                with tarfile.open(fileobj=buf, mode="w") as tar:
                    entry = tarfile.TarInfo("record")
                    entry.size = 6
                    tar.addfile(entry, io.BytesIO(b"[true]"))
                    link = tarfile.TarInfo("other")
                    link.type = tarfile.SYMTYPE
                    link.linkname = "record"
                    tar.addfile(link)
            value = encoded(buf.getvalue())
            with self.subTest(kind=kind):
                for member, success in (
                    ("record", True),
                    ("missing", False),
                    ("other", False),
                ):
                    rule = Rule(FIELD, "json", ("base64", (kind, member)))
                    rows = list(
                        iter_nodes(json.dumps({"data": value}), embedded=[rule])
                    )
                    self.assertEqual(len(rows), 6 if success else 3)
                    if success:
                        self.assertIs(rows[-1].value, True)

    def test_empty_corrupt_and_oversized_payloads(self):
        with patch("krang.embedded._LIMIT", 8):
            for value in ("", "???", encoded(b"<too-large/>")):
                data = json.dumps({"data": value})
                self.assertEqual(
                    list(iter_nodes(data, embedded=[Rule(FIELD, "xml", ("base64",))])),
                    list(iter_nodes(data)),
                )

    def test_new_readers_skip_bad_occurrences_and_resume(self):
        cases = [
            (Rule(FIELD, "csv"), 'first\n"unclosed', "id,id"),
        ]
        if find_spec("yaml"):
            cases.append((Rule(FIELD, "yaml"), r'"\U00110000"', "key: &ref [1, *ref]"))
        if find_spec("tomlkit"):
            cases.append((Rule(FIELD, "toml"), "a=1\na=2", "a=0xFF"))
        for rule, bad, good in cases:
            with self.subTest(format=rule.format):
                data = (
                    '{"data":' + json.dumps(bad) + ',"data":' + json.dumps(good) + "}"
                )
                errors = []
                nodes = list(
                    iter_nodes(
                        data,
                        embedded=[rule],
                        on_skip=lambda i, msg, errors=errors: errors.append(i),
                    )
                )
                self.assertEqual(errors, [2])
                self.assertEqual((nodes[2].value, nodes[3].value), (bad, good))
                self.assertEqual((nodes[4].kind, nodes[4].parent_id), ("document", 3))

    def test_configuration_and_missing_dependency_are_not_bad_data(self):
        with self.assertRaises(ValueError):
            Rule((), "json")
        with self.assertRaises(ValueError):
            Rule(FIELD, "csv", ("unknown",))  # ty: ignore[invalid-argument-type]
        rule = Rule(FIELD, "html")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            list(iter_nodes("{}", embedded=[rule, rule]))
        with (
            patch.dict("sys.modules", {"html5lib": None}),
            self.assertRaises(ImportError),
        ):
            list(iter_nodes('{"data":"<p>hello"}', embedded=[rule]))

    @unittest.skipUnless(find_spec("html5lib"), "requires krang[html]")
    def test_html_script_contains_json(self):
        ns = "http://www.w3.org/1999/xhtml"
        path = tuple(
            Step("child", "element", name, ns) for name in ("html", "head", "script")
        ) + (Step("child", "text", None, None),)
        rule = Rule(FIELD, "html", ("base64",), (Rule(path, "json"),))
        value = encoded(b'<script>{"n":1.00}</script><p>still here')
        nodes = list(iter_nodes(json.dumps({"data": value}), embedded=[rule]))
        self.assertEqual(
            [n.number_token for n in nodes if n.kind == "number"], ["1.00"]
        )
        self.assertEqual(nodes[-1].value, "still here")
        self.assertEqual(nodes[nodes[-1].parent_id or 0].name, "p")

    def test_header_setting_applies_to_embedded_csv(self):
        data = json.dumps({"data": "id\n007"})
        for header, expected in [
            (True, [("id", "007")]),
            (False, [(None, "id"), (None, "007")]),
        ]:
            nodes = shred(data, embedded=[Rule(FIELD, "csv")], header=header)
            cells = nodes.filter("kind = 'string' AND depth > 2").order("node_id")
            self.assertEqual(cells.project("name, value").fetchall(), expected)

    def test_parquet_includes_embedded_documents(self):
        data = json.dumps({"data": "id,id\n1,2"})
        rules = [Rule(FIELD, "csv")]
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "nodes.parquet")
            nodes = shred(data, embedded=rules)
            nodes.project("* EXCLUDE (variant_id)").write_parquet(path)
            rows = duckdb.read_parquet(path).order("node_id").to_dicts()
        self.assertEqual(rows, [n.to_dict() for n in iter_nodes(data, embedded=rules)])

    def test_cli_rules_and_diagnostics(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "rules.json"
            path.write_text(
                json.dumps(
                    [
                        {
                            "path": FIELD,
                            "format": "json",
                            "handlers": ["base64"],
                            "nested": [{"path": FIELD, "format": "csv"}],
                        }
                    ]
                )
            )
            data = json.dumps({"data": encoded(b'{"data":"id,id"}')}).encode()
            result = cli("--embedded", path, data=data)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                [json.loads(r)["kind"] for r in result.stdout.splitlines()].count(
                    "document"
                ),
                3,
            )
            skipped = cli("--embedded", path, data=b'{"data":"?"}')
            self.assertEqual(skipped.returncode, 0)
            self.assertIn(b"skipped embedding at node 2", skipped.stderr)
            self.assertEqual(len(skipped.stdout.splitlines()), 3)
            path.write_text('[{"path": [], "format":"bogus"}]')
            failed = cli("--embedded", path, data=data)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse(failed.stdout)
            self.assertNotIn(b"Traceback", failed.stderr)
