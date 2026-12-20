"""The command line is a consumer of the same public iterator as library users."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import get_args

from . import Format, Node, Rule, Step, shred, write_parquet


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="krang",
        description="Shred one structured document (default: JSON Lines).",
    )
    parser.add_argument(
        "file", nargs="?", default="-", help="input file or - for stdin (default)"
    )
    parser.add_argument(
        "-f",
        "--format",
        choices=get_args(Format),
        help="input format (only XML and JSON auto-detected)",
    )
    parser.add_argument(
        "--embedded",
        type=Path,
        metavar="RULES.json",
        help="parse selected values as embedded documents",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "-t",
        "--tree",
        action="store_true",
        help="show an indented tree instead of JSON Lines",
    )
    output.add_argument(
        "--parquet",
        metavar="PATH",
        help="write Zstandard-compressed Parquet to PATH or - for stdout (requires krang[parquet])",
    )
    args = parser.parse_args(argv)
    source = sys.stdin.buffer if args.file == "-" else Path(args.file)
    try:
        rules = ()
        if args.embedded:
            try:
                rules = _rules(json.loads(args.embedded.read_text(encoding="utf-8")))
            except (KeyError, TypeError, ValueError) as exc:
                parser.error(f"invalid embedded rules in {args.embedded}: {exc}")
        nodes = shred(source, format=args.format, embedded=rules, on_skip=_skip)
        if args.parquet is not None:
            target = sys.stdout.buffer if args.parquet == "-" else Path(args.parquet)
            if (
                isinstance(source, Path)
                and isinstance(target, Path)
                and target.exists()
                and target.samefile(source)
            ):
                parser.error("Parquet output must not be the input file")
            if (
                args.embedded
                and isinstance(target, Path)
                and target.exists()
                and target.samefile(args.embedded)
            ):
                parser.error("Parquet output must not be the rules file")
            write_parquet(nodes, target)
        else:
            for node in nodes:
                print(_tree_line(node) if args.tree else node.to_json())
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
