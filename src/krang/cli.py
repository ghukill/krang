"""The command line is a consumer of the same public iterator as library users."""

from __future__ import annotations

import argparse
import json
import os
import sys
from io import TextIOWrapper
from pathlib import Path
from typing import get_args

from . import (
    Format,
    Node,
    Rule,
    Step,
    shred,
    write_csv,
    write_duckdb,
    write_parquet,
    write_tsv,
)
from ._output import text_output

_INPUTS = get_args(Format)
_INPUT_SUFFIXES = {fmt: fmt for fmt in _INPUTS} | {"htm": "html", "yml": "yaml"}
_OUTPUTS = ("jsonl", "csv", "tsv", "parquet", "duckdb", "tree")


def _rules(items: list) -> tuple[Rule, ...]:
    if not isinstance(items, list):
        raise TypeError("expected a JSON array of embedded rules")
    rules = []
    for item in items:
        if not isinstance(item, dict) or set(item) - {
            "path",
            "format",
            "handlers",
            "nested",
        }:
            raise ValueError("invalid embedded rule")
        if not isinstance(item.get("handlers", []), list) or not isinstance(
            item.get("path"), list
        ):
            raise TypeError("path and handlers must be arrays")
        rules.append(
            Rule(
                path=tuple(Step(*step) for step in item["path"]),
                format=item["format"],
                handlers=tuple(
                    tuple(h) if isinstance(h, list) else h
                    for h in item.get("handlers", [])
                ),
                nested=_rules(item.get("nested", [])),
            )
        )
    return tuple(rules)


def _skip(node_id: int, reason: str) -> None:
    print(f"krang: skipped embedding at node {node_id}: {reason}", file=sys.stderr)


def _display(value: object) -> str:
    # Show real multilingual text, but still escape controls and lone surrogates.
    text = json.dumps(value, ensure_ascii=False)
    return text.encode("utf-8", errors="backslashreplace").decode("utf-8")


def _tree_line(node: Node) -> str:
    line = f"{'  ' * node.depth}{node.node_id} {node.kind}"
    if node.name is not None:
        if node.relationship == "member":
            line += " " + _display(node.name)
        else:
            line += " " + (f"{node.prefix}:" if node.prefix else "") + node.name
    if node.relationship == "item":
        line += f" [{node.position}]"
    elif node.relationship in ("key", "value", "embedded"):
        line += f" [{node.relationship}]"
    for prefix, uri in (node.namespace_declarations or {}).items():
        key = f"xmlns:{prefix}" if prefix else "xmlns"
        line += f" {key}={_display(uri)}"
    if node.value is not None:
        line += " = " + (node.number_token or _display(node.value))
    return line


def _arguments(argv: list[str]) -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    parser = argparse.ArgumentParser(
        prog="krang",
        description="Shred one or more documents from a single input into an ordered stream of nodes.",
        epilog=(
            "Formats default to file extensions, then XML/JSON detection and JSON Lines output. "
            "Parquet requires krang[parquet]. DuckDB needs a new file."
        ),
        allow_abbrev=False,
    )
    inputs = parser.add_argument_group("input")
    paths = inputs.add_mutually_exclusive_group()
    paths.add_argument(
        "file", nargs="?", metavar="INPUT", help="input path (or use -i)"
    )
    paths.add_argument(
        "-i", "--input", metavar="PATH", help="file or - for stdin (default)"
    )
    inputs.add_argument(
        "-f",
        "--from",
        dest="reader",
        metavar="FORMAT",
        choices=("auto", *_INPUTS),
        help=", ".join((*_INPUTS, "auto")),
    )
    inputs.add_argument(
        "--documents",
        metavar="SELECTOR",
        help="shred each match separately: XPath (XML), JSONPath (JSON), or CSS (HTML)",
    )
    inputs.add_argument(
        "--format", dest="reader", choices=_INPUTS, help=argparse.SUPPRESS
    )
    outputs = parser.add_argument_group("output")
    outputs.add_argument(
        "-o", "--output", metavar="PATH", help="file or - for stdout (default)"
    )
    formats = outputs.add_mutually_exclusive_group()
    formats.add_argument(
        "-t",
        "--to",
        dest="writer",
        metavar="FORMAT",
        choices=_OUTPUTS,
        help=", ".join(_OUTPUTS),
    )
    formats.add_argument(
        "--tree",
        dest="writer",
        action="store_const",
        const="tree",
        help=argparse.SUPPRESS,
    )
    formats.add_argument("--parquet", metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument_group("processing").add_argument(
        "--embedded",
        type=Path,
        metavar="RULES.json",
        help="parse selected values as embedded documents",
    )
    # Old scripts use -t both before and after the input path. A format name
    # following -t takes precedence; --tree remains unambiguous.
    for i, arg in enumerate(argv):
        if arg == "--":
            break
        if arg == "-t" and (i + 1 == len(argv) or argv[i + 1] not in _OUTPUTS):
            argv[i] = "--tree"
    args = parser.parse_args(argv)
    if args.parquet is not None:
        if args.output is not None:
            parser.error("--parquet cannot be combined with --output")
        args.output, args.writer = args.parquet, "parquet"
    args.file = args.input or args.file or "-"
    args.output = args.output or "-"
    if args.reader is None:
        args.reader = _INPUT_SUFFIXES.get(Path(args.file).suffix[1:].lower())
    elif args.reader == "auto":
        args.reader = None
    if args.writer is None:
        suffix = Path(args.output).suffix[1:].lower()
        args.writer = suffix if suffix in _OUTPUTS else "jsonl"
    if args.writer == "duckdb" and args.output == "-":
        parser.error("DuckDB requires --output PATH, not stdout")
    return parser, args


def main(argv: list[str] | None = None) -> int:
    parser, args = _arguments(sys.argv[1:] if argv is None else argv.copy())
    source = sys.stdin.buffer if args.file == "-" else Path(args.file)
    target = None if args.output == "-" else Path(args.output)
    try:
        rules = ()
        if args.embedded:
            try:
                rules = _rules(json.loads(args.embedded.read_text(encoding="utf-8")))
            except (KeyError, TypeError, ValueError) as exc:
                parser.error(f"invalid embedded rules in {args.embedded}: {exc}")
        if target is not None and target.exists():
            if isinstance(source, Path) and target.samefile(source):
                parser.error("output must not be the input file")
            if args.embedded and target.samefile(args.embedded):
                parser.error("output must not be the rules file")
        nodes = shred(
            source,
            format=args.reader,
            documents=args.documents,
            embedded=rules,
            on_skip=_skip,
        )
        if target is None and isinstance(sys.stdout, TextIOWrapper):
            # csv.writer supplies its own line endings, including on Windows.
            sys.stdout.reconfigure(encoding="utf-8", errors="strict", newline="")
        if args.writer == "duckdb":
            assert target is not None
            write_duckdb(nodes, target)
        elif args.writer == "parquet":
            write_parquet(nodes, target or sys.stdout.buffer)
        elif args.writer == "csv":
            write_csv(nodes, target or sys.stdout)
        elif args.writer == "tsv":
            write_tsv(nodes, target or sys.stdout)
        else:
            render = _tree_line if args.writer == "tree" else Node.to_json
            with text_output(target or sys.stdout) as stream:
                for node in nodes:
                    line = render(node)
                    if (
                        args.writer == "tree"
                        and args.documents is not None
                        and node.depth == 0
                    ):
                        line += f" [{node.document_id}]"
                    print(line, file=stream)
        sys.stdout.flush()
    except BrokenPipeError:
        # A consumer like `head` finished early. Avoid a second flush at exit.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 0
    except (OSError, ValueError, ImportError) as exc:
        print(f"krang: {args.file}: {exc}", file=sys.stderr)
        return 1
    return 0
