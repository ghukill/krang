import unittest
from dataclasses import fields
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from krang import Node, shred
from tests.test_cli import cli


class TestParquetOptions(unittest.TestCase):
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


class TestParquet(unittest.TestCase):
    def test_xml_columns_order_compression_and_namespaces(self):
        xml = '<r xmlns="urn:r" xmlns:a="urn:a"><a:c a:x="42"/>café<b xmlns=""/></r>'
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "out.parquet")
            result = cli("-o", path, data=xml.encode())
            self.assertEqual(result.returncode, 0, result.stderr)
            table = duckdb.read_parquet(path)
            self.assertEqual(table.columns, [f.name for f in fields(Node)])
            self.assertEqual(
                table.fetchall(),
                shred(xml).project("* EXCLUDE (variant_id)").fetchall(),
            )
            self.assertEqual(
                duckdb.execute(
                    "SELECT DISTINCT compression FROM parquet_metadata(?)", [path]
                ).fetchall(),
                [("ZSTD",)],
            )

    def test_json_types_tokens_and_duplicate_keys(self):
        huge = "9" * 5000
        data = '{"x":"false","x":false,"y":[true,null,"",-0,1.2300e+400,' + huge + "]}"
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "out.parquet")
            shred(data).write_parquet(path)
            rows = duckdb.read_parquet(path).order("node_id").to_dicts()[2:]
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
        invalid = "<x><y/>" + " " * 70_000 + "</wrong>"
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.parquet"
            path.write_bytes(b"original")
            for target in [path, "-"]:
                result = cli("--parquet", target, data=invalid.encode())
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)
            self.assertEqual(path.read_bytes(), b"original")
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_cli_file_and_binary_stdout(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.xml"
            source.write_bytes(b"<t>title</t>")
            target = Path(tmp) / "out.parquet"
            for args in [("--parquet", target), ("-o", target)]:
                result = cli(source, *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(result.stdout)
                table = duckdb.read_parquet(str(target)).fetchall()
                self.assertEqual([row[7] for row in table], [None, None, "title"])
            for args in [("-f", "xml", "--parquet", "-"), (source, "--to", "parquet")]:
                pipe = cli(*args, data=source.read_bytes())
                self.assertEqual(pipe.returncode, 0, pipe.stderr)
                target.write_bytes(pipe.stdout)
                self.assertEqual(table, duckdb.read_parquet(str(target)).fetchall())

    def test_cli_reports_errors_without_binary_output(self):
        for data in [b"<x>", b'"\\ud800"', b'{"\\ud800":true}']:
            with self.subTest(data=data):
                result = cli("--parquet", "-", data=data)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)
                self.assertIn(b"krang:", result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)


class TestParquetFolder(unittest.TestCase):
    def test_folders_from_separate_runs_read_as_one(self):
        with TemporaryDirectory() as tmp:
            for i in (1, 2):
                result = cli(
                    "--sql",
                    f"SELECT 'd{i}' AS document_id, '<a><b id=\"{i}\" t=\"x\">{i}</b></a>' AS document",
                    "--variant-skip-attribute",
                    "id",
                    "-o",
                    f"{tmp}/run{i}/",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(result.stdout)
            self.assertEqual(
                sorted(path.name for path in Path(tmp, "run1").iterdir()),
                ["nodes.parquet", "pathways.parquet", "variants.parquet"],
            )
            read = {
                name: f"(SELECT DISTINCT * FROM '{tmp}/*/{name}.parquet')"
                for name in ("nodes", "pathways", "variants")
            }
            self.assertEqual(
                duckdb.execute(
                    f"""
                    SELECT document_id, path, value, [a.name FOR a IN attributes]
                    FROM {read["nodes"]} JOIN {read["variants"]} USING (variant_id)
                    JOIN {read["pathways"]} USING (pathway_id)
                    WHERE kind = 'text' ORDER BY ALL
                    """
                ).fetchall(),
                [("d1", "a/b", "1", ["t"]), ("d2", "a/b", "2", ["t"])],
            )

    def test_a_folder_is_new_and_complete(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "out"
            result = cli("-t", "parquet", "-o", f"{folder}/", data=b"<a></b>")
            self.assertEqual(result.returncode, 1)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            folder.mkdir()
            result = cli("-o", f"{folder}/", data=b"<a/>")
            self.assertEqual(result.returncode, 0, result.stderr)
            before = (folder / "nodes.parquet").read_bytes()
            result = cli("-o", f"{folder}/", data=b"<b/>")
            self.assertIn(b"Refusing to overwrite", result.stderr)
            self.assertEqual((folder / "nodes.parquet").read_bytes(), before)
            result = cli("-t", "csv", "-o", f"{tmp}/csv/", data=b"<a/>")
            self.assertIn(b"requires Parquet", result.stderr)
