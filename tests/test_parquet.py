import io
import unittest
from dataclasses import fields
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from krang import Node, ShredError, shred, write_parquet
from tests.test_cli import cli


class TestParquetOptions(unittest.TestCase):
    def test_missing_extra(self):
        with (
            patch.dict("sys.modules", {"pyarrow": None, "pyarrow.parquet": None}),
            self.assertRaisesRegex(ImportError, r"krang\[parquet\]"),
        ):
            write_parquet(shred("false"), io.BytesIO())

    def test_invalid_row_group_size(self):
        with self.assertRaisesRegex(ValueError, "row_group_size"):
            write_parquet(shred("true"), io.BytesIO(), row_group_size=0)

    def test_exclusive_cli_formats(self):
        result = cli("--tree", "--parquet", "-", data=b"false")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(result.stdout)
        self.assertIn(b"--tree", result.stderr)

    def test_cli_does_not_replace_input(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.xml"
            path.write_bytes(b"<x/>")
            result = cli(path, "--parquet", path)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.read_bytes(), b"<x/>")


@unittest.skipUnless(find_spec("pyarrow"), "requires krang[parquet]")
class TestParquet(unittest.TestCase):
    def test_xml_columns_order_compression_and_groups(self):
        import pyarrow.parquet as pq

        xml = '<r xmlns="urn:r" xmlns:a="urn:a"><a:c a:x="42"/>café<b xmlns=""/></r>'
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.parquet"
            write_parquet(shred(xml), path, row_group_size=2)
            with pq.ParquetFile(path) as file:
                table = file.read()
                self.assertEqual(file.metadata.format_version, "2.6")
                self.assertEqual(file.num_row_groups, 3)
                group = file.metadata.row_group(0)
                for i in range(group.num_columns):
                    self.assertEqual(group.column(i).compression, "ZSTD")
        self.assertEqual(table.column_names, [f.name for f in fields(Node)])
        self.assertEqual(
            table.to_pylist(maps_as_pydicts="strict"), [n.to_dict() for n in shred(xml)]
        )

    def test_json_types_tokens_and_duplicate_keys(self):
        import pyarrow.parquet as pq

        huge = "9" * 5000
        data = '{"x":"false","x":false,"y":[true,null,"",-0,1.2300e+400,' + huge + "]}"
        sink = io.BytesIO()
        write_parquet(shred(data), sink)
        self.assertFalse(sink.closed)
        with pq.ParquetFile(sink) as file:
            rows = file.read().to_pylist()[2:]
        self.assertEqual([r["name"] for r in rows[:3]], ["x", "x", "y"])
        self.assertEqual(
            [(r["kind"], r["value"], r["number_token"]) for r in rows],
            [
                ("string", "false", None),
                ("boolean", "false", None),
                ("array", None, None),
                ("boolean", "true", None),
                ("null", None, None),
                ("string", "", None),
                ("number", "-0", "-0"),
                ("number", "1.2300e+400", "1.2300e+400"),
                ("number", huge, huge),
            ],
        )

    def test_late_parse_failure_does_not_publish_a_prefix(self):
        # Expat has already yielded nodes and the writer has flushed row groups.
        invalid = "<x><y/>" + " " * 70_000 + "</wrong>"
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.parquet"
            path.write_bytes(b"original")
            sink = io.BytesIO()
            for target in [path, sink]:
                with self.assertRaises(ShredError):
                    write_parquet(shred(invalid), target, row_group_size=1)
            self.assertEqual(path.read_bytes(), b"original")
            self.assertEqual(list(Path(tmp).iterdir()), [path])
            self.assertEqual(sink.getvalue(), b"")

    def test_cli_file_and_binary_stdout(self):
        import pyarrow.parquet as pq

        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.xml"
            source.write_bytes(b"<t>title</t>")
            target = Path(tmp) / "out.parquet"
            result = cli(source, "--parquet", target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, b"")
            pipe = cli("-f", "xml", "--parquet", "-", data=source.read_bytes())
            self.assertEqual(pipe.returncode, 0, pipe.stderr)
            with pq.ParquetFile(io.BytesIO(pipe.stdout)) as file:
                table = file.read()
            self.assertEqual(table["value"].to_pylist(), [None, None, "title"])
            self.assertEqual(table, pq.read_table(target))
            target.unlink()
            result = cli(source, "-o", target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(result.stdout)
            self.assertEqual(table, pq.read_table(target))
            pipe = cli(source, "--to", "parquet")
            self.assertEqual(pipe.returncode, 0, pipe.stderr)
            self.assertEqual(table, pq.read_table(io.BytesIO(pipe.stdout)))

    def test_cli_reports_errors_without_binary_output(self):
        for data in [b"<x>", b'"\\ud800"', b'{"\\ud800":true}']:
            with self.subTest(data=data):
                result = cli("--parquet", "-", data=data)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)
                self.assertIn(b"krang:", result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)
