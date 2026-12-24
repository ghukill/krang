import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from krang import shred


def cli(*args, data=b""):
    return subprocess.run(
        [sys.executable, "-m", "krang", *args],
        input=data,
        capture_output=True,
        check=False,
    )


class TestCLI(unittest.TestCase):
    def test_stdin_and_filename_match_library(self):
        path = Path(__file__).resolve().parents[1] / "examples" / "animals.xml"
        expected = (
            shred(path).project("* EXCLUDE (variant_id)").order("node_id").to_dicts()
        )
        for result in (
            cli(path),
            cli("-", data=path.read_bytes()),
            cli(data=path.read_bytes()),
        ):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, b"")
            self.assertEqual(
                [json.loads(line) for line in result.stdout.splitlines()], expected
            )

    def test_explicit_formats_override_extensions_and_auto_ignores_them(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.csv"
            source.write_bytes(b"<a/>")
            target = Path(tmp) / "out.tsv"
            for reader in ("xml", "auto"):
                result = cli(
                    "--input",
                    source,
                    "--from",
                    reader,
                    "--output",
                    target,
                    "--to",
                    "tree",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(result.stdout)
                self.assertEqual(target.read_text(), "0 document\n  1 element a\n")
            self.assertEqual(cli("-t", source).stdout, cli(source, "--tree").stdout)

    def test_json_lines_file_and_stdin(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "records.jsonl"
        data = b'{"x":1.00}\nnull\n'
        path.write_bytes(data)
        for result in (
            cli(path, "--tree"),
            cli("shred", "-", "--from", "jsonl", "--to", "tree", data=data),
        ):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout,
                b'0 document [1]\n  1 object\n    2 number "x" = 1.00\n'
                b"0 document [2]\n  1 null\n",
            )
        for reader in ("json", "auto"):
            self.assertIn(b"Extra data", cli(path, "--from", reader).stderr)

    def test_inference_and_fallback(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "data.TSV"
            source.write_bytes(b"id\tvalue\n1\t007\n")
            expected = cli(
                "-i",
                "-",
                "-f",
                "tsv",
                "-o",
                "-",
                "-t",
                "tree",
                data=source.read_bytes(),
            )
            self.assertEqual(expected.returncode, 0, expected.stderr)
            self.assertIn(b'"007"', expected.stdout)
            tree = Path(tmp) / "data.tree"
            result = cli(source, "-o", tree)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(tree.read_bytes(), expected.stdout)
            unknown = Path(tmp) / "input.dat"
            unknown.write_bytes(b"true")
            output = Path(tmp) / "output.dat"
            result = cli(unknown, "-o", output)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output.read_bytes(), cli(data=b"true").stdout)

    def test_invalid_option_combinations(self):
        for args in [
            ("input.xml", "-i", "-"),
            ("--parquet", "-", "-o", "-"),
            ("--tree", "--to", "csv"),
            ("--to", "duckdb"),
            ("-t", "duckdb", "-o", "-"),
        ]:
            with self.subTest(args=args):
                result = cli(*args, data=b"true")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(result.stdout)
                self.assertNotIn(b"Traceback", result.stderr)

    def test_file_outputs_preserve_source_rules_and_previous_file_on_failure(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "bad.xml"
            invalid = b"<x><y/>" + b" " * 70_000 + b"</wrong>"
            source.write_bytes(invalid)
            rules = Path(tmp) / "rules.json"
            rules.write_bytes(b"[]")
            for target in (source, rules):
                result = cli(source, "--embedded", rules, "-o", target, "-t", "csv")
                self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(source.read_bytes(), invalid)
            self.assertEqual(rules.read_bytes(), b"[]")
            for fmt in ("jsonl", "tree", "csv", "tsv"):
                target = Path(tmp) / f"nodes.{fmt}"
                target.write_bytes(b"original")
                result = cli(source, "-o", target)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse(result.stdout)
                self.assertEqual(target.read_bytes(), b"original")

    def test_escaped_text_and_numbers_are_one_line_each(self):
        result = cli(
            "--format",
            "json",
            "--single-document",
            data=b'["a\\nb",-0,1e400,false,null]',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        values = [
            json.loads(line, parse_int=str, parse_float=str)["value"]
            for line in result.stdout.splitlines()
        ]
        self.assertEqual(values, [None, None, "a\nb", "-0", "1e400", False, None])

    def test_tree_opt_in(self):
        result = cli("--tree", data=b'<foo animal="true">42</foo>')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.decode().splitlines(),
            [
                "0 document",
                "  1 element foo",
                '    2 attribute animal = "true"',
                '    3 text = "42"',
            ],
        )

    def test_preserve_whitespace(self):
        xml = b"<r>\n  <a/>\n</r>"
        compact = cli("--tree", data=xml)
        self.assertEqual(compact.returncode, 0, compact.stderr)
        self.assertEqual(
            compact.stdout, b"0 document\n  1 element r\n    2 element a\n"
        )
        full = cli("--tree", "--preserve-whitespace", data=xml)
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertEqual(
            full.stdout,
            b'0 document\n  1 element r\n    2 text = "\\n  "\n'
            b'    3 element a\n    4 text = "\\n"\n',
        )

    def test_tree_displays_non_ascii_without_losing_escapes(self):
        result = cli("-t", data=r'{"書名":"Café\n猫\ud800"}'.encode())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(r'string "書名" = "Café\n猫\ud800"', result.stdout.decode())

    def test_failures_are_not_data(self):
        for result in [
            cli(data=b"<foo>"),
            cli(data=b"null null"),
            cli("missing.input"),
        ]:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"krang:", result.stderr)
            self.assertNotIn(b"Traceback", result.stderr)
            for line in result.stdout.splitlines():
                self.assertIn("node_id", json.loads(line))
