import csv
import io
import json
import unittest
from dataclasses import fields
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from krang import Node, ShredError, shred, write_csv, write_duckdb, write_tsv
from tests.test_cli import cli


class TestDelimited(unittest.TestCase):
    def test_header_types_null_escaping_and_quoting(self):
        data = r'{"":"","x":null,"x":"\\N","z":"\\\\N","a":false,"n":-0,"b":1.2300e+400,"c":"猫,\t\"\r\n"}'
        for write, delimiter in ((write_csv, ","), (write_tsv, "\t")):
            with self.subTest(delimiter=delimiter):
                stream = io.StringIO(newline="")
                write(shred(data), stream)
                stream.seek(0)
                reader = csv.DictReader(stream, delimiter=delimiter)
                self.assertEqual(reader.fieldnames, [f.name for f in fields(Node)])
                rows = list(reader)
                self.assertEqual(rows[0]["parent_id"], r"\N")
                self.assertEqual([r["name"] for r in rows[2:5]], ["", "x", "x"])
                self.assertEqual(
                    [r["value"] for r in rows[2:]],
                    [
                        "",
                        r"\N",
                        r"\\N",
                        r"\\\N",
                        "false",
                        "-0",
                        "1.2300e+400",
                        '猫,\t"\r\n',
                    ],
                )
                self.assertEqual(rows[-2]["number_token"], "1.2300e+400")

    def test_cli_inferred_files_and_explicit_stdout_match_api(self):
        data = '<x xmlns="urn:x" xmlns:a="urn:a">café</x>'.encode()
        with TemporaryDirectory() as tmp:
            for fmt, write, delimiter in (
                ("csv", write_csv, ","),
                ("tsv", write_tsv, "\t"),
            ):
                path = Path(tmp) / f"nodes.{fmt}"
                result = cli("-o", path, data=data)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(result.stdout)
                pipe = cli("--to", fmt, data=data)
                self.assertEqual(pipe.returncode, 0, pipe.stderr)
                self.assertEqual(path.read_bytes(), pipe.stdout)
                write(shred(data), path)
                self.assertEqual(path.read_bytes(), pipe.stdout)
                with path.open(encoding="utf-8", newline="") as stream:
                    rows = list(csv.DictReader(stream, delimiter=delimiter))
                self.assertEqual(
                    json.loads(rows[1]["namespace_declarations"]),
                    {"": "urn:x", "a": "urn:a"},
                )


class TestDuckDBOptions(unittest.TestCase):
    def test_missing_extra(self):
        with (
            patch.dict("sys.modules", {"duckdb": None}),
            self.assertRaisesRegex(ImportError, r"krang\[duckdb\]"),
        ):
            write_duckdb(shred("true"), "unused.duckdb")


@unittest.skipUnless(find_spec("duckdb"), "requires krang[duckdb]")
class TestDuckDB(unittest.TestCase):
    def test_cli_xml_schema_and_existing_database(self):
        import duckdb

        data = b'<x xmlns="urn:x" xmlns:a="urn:a"><a:b attr=""/></x>'
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.duckdb"
            result = cli("-o", path, data=data)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(result.stdout)
            result = cli("--to", "duckdb", "-o", path, data=b"false")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"overwrite", result.stderr)
            with duckdb.connect(str(path), read_only=True) as db:
                self.assertEqual(db.execute("SHOW TABLES").fetchall(), [("nodes",)])
                query = db.execute("SELECT * FROM nodes ORDER BY node_id")
                self.assertEqual(
                    [col[0] for col in query.description],
                    [f.name for f in fields(Node)],
                )
                self.assertEqual(
                    query.fetchall(), [tuple(n.to_dict().values()) for n in shred(data)]
                )

    def test_json_tokens_and_batches(self):
        import duckdb

        data = (
            '{"x":false,"x":"false","x":null,"x":"","x":-0,"x":1.2300e+400,"y":['
            + "0," * 10000
            + "1]}"
        )
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.db"
            write_duckdb(shred(data), path)
            with duckdb.connect(str(path), read_only=True) as db:
                rows = db.execute(
                    "SELECT kind, value, number_token FROM nodes WHERE name = 'x' ORDER BY node_id"
                ).fetchall()
                self.assertEqual(
                    rows,
                    [
                        ("boolean", "false", None),
                        ("string", "false", None),
                        ("null", None, None),
                        ("string", "", None),
                        ("number", "-0", "-0"),
                        ("number", "1.2300e+400", "1.2300e+400"),
                    ],
                )
                self.assertEqual(
                    db.execute("SELECT count(*), max(node_id) FROM nodes").fetchone(),
                    (10010, 10009),
                )

    def test_failures_do_not_leave_a_database(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.duckdb"
            for data in ("<x>" + "<y/>" * 20000 + "</wrong>", r'"\ud800"'):
                with self.assertRaises(ShredError):
                    write_duckdb(shred(data), path)
                self.assertEqual(list(Path(tmp).iterdir()), [])
