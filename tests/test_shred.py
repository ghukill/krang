import io
import json
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from krang import ShredError, Step, shred, with_paths
from krang.parse import iter_nodes

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class ShortReads:
    """Non-seekable input with arbitrarily short reads."""

    def __init__(self, chunks):
        self.chunks = iter(chunks)

    def read(self, size):
        return next(self.chunks, b"")


def rows(data):
    return [
        (n.node_id, n.parent_id, n.relationship, n.position, n.kind, n.name, n.value)
        for n in iter_nodes(data)
    ]


class TestXML(unittest.TestCase):
    def test_spec_example(self):
        self.assertEqual(
            rows('<foo><bar animal="true">42</bar></foo>'),
            [
                (0, None, None, None, "document", None, None),
                (1, 0, "child", 1, "element", "foo", None),
                (2, 1, "child", 1, "element", "bar", None),
                (3, 2, "attribute", None, "attribute", "animal", "true"),
                (4, 2, "child", 1, "text", None, "42"),
            ],
        )

    def test_attribute_only_and_empty_elements(self):
        nodes = list(iter_nodes('<a><b x="" y="42"/><b></b></a>'))
        self.assertEqual([n.value for n in nodes if n.kind == "attribute"], ["", "42"])
        self.assertEqual([n.position for n in nodes if n.name == "b"], [1, 2])
        self.assertFalse(any(n.kind == "text" for n in nodes))

    def test_skip_only_whitespace_with_newlines_before_numbering(self):
        xml = "<r>\r\n  <a/>\n\t<b/>\n</r>"
        self.assertEqual(rows(xml), rows("<r><a/><b/></r>"))
        nodes = shred(xml, preserve_whitespace=True)
        texts = nodes.filter("kind = 'text'").order("node_id")
        self.assertEqual(
            texts.project("position, value").fetchall(),
            [(1, "\n  "), (3, "\n\t"), (5, "\n")],
        )

    def test_whitespace_filter_uses_complete_xml_text_nodes(self):
        source = ShortReads(
            [b"<p>\n ", b" Hello\n  <b/> <i/>\t  <x/>\n&#160;<y/>\n", b"\t</p>"]
        )
        self.assertEqual(
            [n.value for n in iter_nodes(source) if n.kind == "text"],
            ["\n  Hello\n  ", " ", "\t  ", "\n\xa0"],
        )

    def test_mixed_content_and_markup(self):
        xml = "<?pre one?><p>There are <em>42</em> cats.<!--ok--> <?inner x?></p><!--end-->"
        nodes = list(iter_nodes(xml))
        self.assertEqual(
            [(n.position, n.kind, n.name, n.value) for n in nodes if n.parent_id == 2],
            [
                (1, "text", None, "There are "),
                (2, "element", "em", None),
                (3, "text", None, " cats."),
                (4, "comment", None, "ok"),
                (5, "text", None, " "),
                (6, "processing-instruction", "inner", "x"),
            ],
        )
        self.assertEqual(
            "".join(str(n.value) for n in nodes if n.kind == "text"),
            "There are 42 cats. ",
        )
        self.assertEqual(
            [(n.position, n.kind) for n in nodes if n.parent_id == 0],
            [(1, "processing-instruction"), (2, "element"), (3, "comment")],
        )

    def test_prefix_aliases_scoping_and_undeclaration(self):
        xml = (
            '<r xmlns="urn:base" xmlns:a="urn:x" xmlns:b="urn:x" id="1">'
            '<a:c b:id="2"/><b:c xmlns:b="urn:y"/><b:c xmlns=""><d/></b:c></r>'
        )
        _, r, attr, first, namespaced, second, third, d = iter_nodes(xml)
        self.assertEqual(
            r.namespace_declarations, {"": "urn:base", "a": "urn:x", "b": "urn:x"}
        )
        self.assertEqual(r.namespace, "urn:base")
        self.assertIsNone(attr.namespace)
        self.assertEqual((first.prefix, first.namespace), ("a", "urn:x"))
        self.assertEqual((namespaced.prefix, namespaced.namespace), ("b", "urn:x"))
        self.assertEqual(second.namespace_declarations, {"b": "urn:y"})
        self.assertEqual(second.namespace, "urn:y")
        self.assertEqual((third.prefix, third.namespace), ("b", "urn:x"))
        self.assertEqual(third.namespace_declarations, {"": ""})
        self.assertIsNone(d.namespace)

    def test_character_data_coalesced_across_chunks(self):
        data = "\ufeff<r>é&amp;<![CDATA[<>]]>&#10;tail</r>".encode()
        source = ShortReads(data[i : i + 1] for i in range(len(data)))
        _, _, text = iter_nodes(source)
        self.assertEqual(text.value, "é&<>\ntail")
        self.assertEqual(list(iter_nodes(data)), list(iter_nodes(io.BytesIO(data))))

    def test_yields_before_reading_whole_xml(self):
        read = []

        def pieces():
            yield b"<p><em>42</em>"
            read.append("end")
            yield b"</p>"

        stream = iter_nodes(ShortReads(pieces()))
        self.assertEqual(
            [next(stream).kind for _ in range(4)],
            ["document", "element", "element", "text"],
        )
        self.assertFalse(read)
        self.assertEqual(list(stream), [])
        self.assertEqual(read, ["end"])

    def test_declared_encoding(self):
        data = '<?xml version="1.0" encoding="iso-8859-1"?><p>café</p>'.encode(
            "latin-1"
        )
        self.assertEqual(list(iter_nodes(data))[-1].value, "café")

    def test_no_doctype_or_entity_resolution(self):
        for dtd in [
            '<!DOCTYPE r SYSTEM "missing.dtd">',
            '<!DOCTYPE r [<!ENTITY x "x">]>',
        ]:
            with self.assertRaisesRegex(ShredError, "DOCTYPE"):
                list(iter_nodes(dtd + "<r/>"))


class TestJSON(unittest.TestCase):
    def test_spec_example(self):
        self.assertEqual(
            rows('{"foo":{"bar":{"animal":true,"value":42}}}'),
            [
                (0, None, None, None, "document", None, None),
                (1, 0, "child", 1, "object", None, None),
                (2, 1, "member", 1, "object", "foo", None),
                (3, 2, "member", 1, "object", "bar", None),
                (4, 3, "member", 1, "boolean", "animal", True),
                (5, 3, "member", 2, "number", "value", 42),
            ],
        )

    def test_duplicate_keys_empty_names_and_typed_values(self):
        nodes = list(iter_nodes('{"":null,"x":"","x":false,"x":0,"x":"0","[]":{}}'))[2:]
        self.assertEqual([n.name for n in nodes], ["", "x", "x", "x", "x", "[]"])
        self.assertEqual([n.position for n in nodes], [1, 2, 3, 4, 5, 6])
        self.assertEqual(
            [n.kind for n in nodes],
            ["null", "string", "boolean", "number", "string", "object"],
        )
        self.assertIs(nodes[2].value, False)
        self.assertIs(type(nodes[3].value), int)

    def test_only_valid_number_tokens_can_be_written_literally(self):
        _, node = iter_nodes("1")
        with self.assertRaises(ValueError):
            replace(node, number_token='1,"extra":42').to_json()

    def test_nested_and_empty_arrays(self):
        self.assertEqual(
            rows('[[],[null],[["x"]],{}]')[2:],
            [
                (2, 1, "item", 1, "array", None, None),
                (3, 1, "item", 2, "array", None, None),
                (4, 3, "item", 1, "null", None, None),
                (5, 1, "item", 3, "array", None, None),
                (6, 5, "item", 1, "array", None, None),
                (7, 6, "item", 1, "string", None, "x"),
                (8, 1, "item", 4, "object", None, None),
            ],
        )

    def test_scalar_roots_and_exact_number_tokens(self):
        for token in ["42", "-0", "1e400", "1.23456789012345678900E-50", "9" * 5000]:
            with self.subTest(token=token[:30]):
                _, node = iter_nodes(token)
                self.assertEqual(node.number_token, token)
                self.assertEqual(node.value, Decimal(token))
                row = json.loads(node.to_json(), parse_float=str, parse_int=str)
                self.assertEqual(row["value"], token)
                self.assertEqual(row["number_token"], token)
        self.assertEqual(list(iter_nodes('"<looks-like-xml/>"'))[-1].kind, "string")
        self.assertEqual(list(iter_nodes("null"))[-1].kind, "null")


class TestCommonModel(unittest.TestCase):
    def test_sources_and_detection(self):
        for data in ["   \n <x>é</x>", '\t {"":true}']:
            expected = list(iter_nodes(data))
            for encoding in ["utf-8-sig", "utf-16"]:
                source = io.BytesIO(data.encode(encoding))
                self.assertEqual(list(iter_nodes(source)), expected)
                self.assertFalse(source.closed)
            self.assertEqual(list(iter_nodes(io.StringIO(data))), expected)
        self.assertEqual(list(iter_nodes("true", format="json"))[-1].value, True)
        with self.assertRaises(ValueError):
            list(iter_nodes("true", format="unknown"))  # ty: ignore[invalid-argument-type]

    def test_invalid_documents_do_not_finish_normally(self):
        for data in [
            "",
            "   ",
            "<a>",
            "<a/><b/>",
            "{",
            "null null",
            "NaN",
            "[Infinity]",
            "-Infinity",
            b"\xff",
            b"<x>\xff</x>",
            b'<?xml version="1.0" encoding="shift_jis"?><x/>',
        ]:
            with self.subTest(data=data), self.assertRaises(ShredError):
                list(iter_nodes(data))
        with self.assertRaises(ShredError):
            list(iter_nodes("true", format="xml"))

    def test_typed_paths_keep_keys_literal(self):
        pairs = list(with_paths(shred('{"a/b":1,"a":{"b":1},"x":[1,2,"3"]}')))
        paths = [p for n, p in pairs if n.value is not None]
        self.assertEqual(pairs[0][1], ())
        self.assertNotEqual(paths[0], paths[1])
        self.assertEqual(paths[0][-1], Step("member", "number", "a/b", None))
        self.assertEqual(paths[2], paths[3])
        self.assertNotEqual(paths[3], paths[4])
        self.assertEqual(len(set(paths)), 4)

    def test_ducks_share_a_parent_with_their_own_goose(self):
        xml = (
            "<root><ordering><duck>100</duck><duck>101</duck><goose>102</goose></ordering>"
            "<ordering><duck>200</duck><duck>201</duck><goose>202</goose></ordering></root>"
        )
        # No parser access or reliance on physical row order after persistence.
        nodes = {n.node_id: n for n in reversed(list(iter_nodes(xml)))}
        goose = next(n for n in nodes.values() if n.value == "202")
        assert goose.parent_id is not None
        group = nodes[goose.parent_id].parent_id
        ducks = {
            n.node_id
            for n in nodes.values()
            if n.name == "duck" and n.parent_id == group
        }
        self.assertEqual(
            {n.value for n in nodes.values() if n.parent_id in ducks}, {"200", "201"}
        )

    def test_relationships_and_scope(self):
        for ext in ["xml", "json"]:
            nodes = [n for n, _ in with_paths(shred(EXAMPLES / f"animals.{ext}"))]
            self.assertEqual([n.node_id for n in nodes], list(range(len(nodes))))
            for n in nodes[1:]:
                assert n.parent_id is not None
                self.assertLess(n.parent_id, n.node_id)
                self.assertEqual(nodes[n.parent_id].depth, n.depth - 1)
            parents = {
                n.parent_id
                for n in nodes
                if n.name == "animal"
                and ((n.kind == "attribute" and n.value == "true") or n.value is True)
            }
            values = [
                n.value
                for n in nodes
                if n.parent_id in parents and (n.kind == "text" or n.name == "value")
            ]
            self.assertEqual(values, ["42"] if ext == "xml" else [42])
