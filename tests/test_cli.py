import json
import subprocess
import sys
import unittest
from pathlib import Path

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
        expected = [n.to_dict() for n in shred(path)]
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

    def test_escaped_text_and_numbers_are_one_line_each(self):
        result = cli("--format", "json", data=b'["a\\nb",-0,1e400,false,null]')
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
