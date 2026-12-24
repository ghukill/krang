"""Shred documents, explore their pathways or open a DuckDB shell."""

from __future__ import annotations

import argparse
import json
import os
import sys
from io import TextIOWrapper
from pathlib import Path
from typing import get_args

import duckdb

from . import Node, Rule, Step
from .output import display
from .pipeline import destination, document_query, export, export_enrichment
from .readers import InputFormat, file_format
from .store import Tables, append_nodes, enrich

_INPUTS = get_args(InputFormat)
_OUTPUTS = ("jsonl", "jsonld", "json-ld", "csv", "tsv", "parquet", "duckdb", "tree")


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


def _tree_line(node: Node) -> str:
    line = f"{'  ' * node.depth}{node.node_id} {node.kind}"
    if node.name is not None:
        if node.relationship == "member":
            line += " " + display(node.name)
        else:
            line += " " + (f"{node.prefix}:" if node.prefix else "") + node.name
    if node.relationship == "item":
        line += f" [{node.position}]"
    elif node.relationship in ("key", "value", "embedded"):
        line += f" [{node.relationship}]"
    for prefix, uri in (node.namespace_declarations or {}).items():
        key = f"xmlns:{prefix}" if prefix else "xmlns"
        line += f" {key}={display(uri)}"
    if node.value is not None:
        line += " = " + (node.number_token or display(node.value))
    return line


def _reader_options(parser: argparse.ArgumentParser) -> None:
    inputs = parser.add_argument_group("reader")
    boundaries = inputs.add_mutually_exclusive_group()
    boundaries.add_argument(
        "--documents",
        metavar="PATH",
        help="one document per XPath or JSONPath match in the original input",
    )
    boundaries.add_argument(
        "--single-document",
        action="store_true",
        help="keep a whole JSON array or CSV/TSV table instead of one document per item or row",
    )
    inputs.add_argument(
        "--column",
        metavar="NAME",
        help="parse this Parquet or CSV/TSV column as one document per row (see --from)",
    )
    inputs.add_argument(
        "--document-id-column",
        "--docuent-id-column",
        metavar="NAME",
        help="retain this Parquet or CSV/TSV field as source_document_id alongside document_id",
    )
    inputs.add_argument(
        "--namespace",
        action="append",
        default=[],
        metavar="PREFIX=URI",
        help="XPath namespace binding (repeatable)",
    )
    inputs.add_argument(
        "-f",
        "--from",
        dest="reader",
        metavar="FORMAT",
        choices=("auto", *_INPUTS),
        help="document format (payload format with --column): "
        + ", ".join((*_INPUTS, "auto")),
    )
    inputs.add_argument(
        "--format", dest="reader", choices=_INPUTS, help=argparse.SUPPRESS
    )
    processing = parser.add_argument_group("processing")
    processing.add_argument(
        "--no-header",
        dest="header",
        action="store_false",
        help="read all CSV/TSV rows as arrays instead of using the first row as names",
    )
    processing.add_argument(
        "--preserve-whitespace",
        action="store_true",
        help="keep XML whitespace-only text nodes containing a newline (skipped by default)",
    )
    processing.add_argument(
        "--embedded",
        type=Path,
        metavar="RULES.json",
        help="parse selected values as embedded documents",
    )


def _skip_options(parser: argparse.ArgumentParser) -> None:
    processing = parser.add_argument_group("variant policy")
    processing.add_argument(
        "--variant-skip-attribute",
        action="append",
        default=[],
        metavar="NAME[,NAME...]",
        help="don't distinguish variants by these XML/HTML attributes; they stay in nodes "
        "(repeatable)",
    )
    processing.add_argument(
        "--variant-skip-delimiter",
        metavar="DELIMITER",
        help="separates names in --variant-skip-attribute (default: comma)",
    )


def _normalize_skips(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.variant_skip_delimiter is not None and not args.variant_skip_attribute:
        parser.error("--variant-skip-delimiter requires --variant-skip-attribute")
    if args.variant_skip_delimiter == "":
        parser.error("--variant-skip-delimiter expects a nonempty delimiter")
    # HTML attribute names can contain commas, but never whitespace
    args.variant_skip_attribute = [
        name.strip()
        for names in args.variant_skip_attribute
        for name in names.split(args.variant_skip_delimiter or ",")
    ]
    if "" in args.variant_skip_attribute:
        parser.error("--variant-skip-attribute expects an attribute name")


def _normalize_input(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    args.namespaces = {}
    for value in args.namespace:
        prefix, _, uri = value.partition("=")
        if not prefix or not uri:
            parser.error("--namespace expects PREFIX=URI")
        args.namespaces[prefix] = uri
    args.file = args.input or args.file or "-"
    args.output = args.output or "-"
    if args.reader is None and args.sql is None:
        args.reader = file_format(Path(args.file))
    elif args.reader == "auto":
        args.reader = None


def table_options(parser: argparse.ArgumentParser, kind: str) -> None:
    parser.add_argument("--schema", default="main")
    parser.add_argument("--nodes", default="nodes")
    if kind != "shred":
        parser.add_argument("--pathways", default="pathways")
    if kind in ("pathways", "variants"):
        parser.add_argument("--node-pathways", help="default: node_<pathways>")
    if kind in ("variants", "explore"):
        parser.add_argument("--variants", default="variants")
        parser.add_argument("--node-variants", help="default: node_<variants>")


def tables_from(args: argparse.Namespace) -> Tables:
    return Tables.named(
        **{k: v for k, v in vars(args).items() if k in Tables.__dataclass_fields__}
    )


def _formats(outputs: argparse._ActionsContainer) -> argparse._MutuallyExclusiveGroup:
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
    return formats


def _writer(
    parser: argparse.ArgumentParser, args: argparse.Namespace, default: str = "jsonl"
) -> None:
    folder = args.output.endswith(("/", os.sep))
    if folder and args.writer in (None, "parquet"):
        args.writer = "parquet-folder"
    elif folder:
        parser.error("a folder output requires Parquet")
    if args.writer is None:
        suffix = Path(args.output).suffix[1:].lower()
        args.writer = suffix if suffix in _OUTPUTS else default
    if args.writer == "json-ld":
        args.writer = "jsonld"
    if args.writer == "duckdb" and args.output == "-":
        parser.error("DuckDB requires --output PATH, not stdout")


def _target(output: str) -> Path | None:
    if output != "-":
        return Path(output)
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="strict", newline="")
    return None


def _broken_pipe() -> int:
    # A consumer like head finished early. Avoid a second flush at exit.
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())
    return 0


def _shred_arguments(
    argv: list[str],
) -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    parser = argparse.ArgumentParser(
        prog="krang shred",
        allow_abbrev=False,
        description="Append documents to DuckDB, or export nodes with --to or --output.",
        usage="krang shred [options] INPUT (DATABASE | -o PATH | --to FORMAT)",
    )
    parser.add_argument("paths", nargs="*", metavar="PATH")
    parser.add_argument("-i", "--input", help="input path or - for stdin")
    parser.add_argument(
        "-o", "--output", help="DuckDB target, export path, or - for stdout"
    )
    _formats(parser)
    parser.add_argument(
        "--recreate", action="store_true", help="replace the target nodes table"
    )
    table_options(parser, "shred")
    _reader_options(parser)
    args = parser.parse_intermixed_args(argv)
    if args.output is None and len(args.paths) == (1 if args.input else 2):
        if args.writer not in (None, "duckdb"):
            parser.error(
                "use --output for a non-DuckDB export, not a positional database"
            )
        args.output = args.paths.pop()
        args.writer = "duckdb"
    if (not args.output and not args.writer) or len(args.paths) > (
        0 if args.input else 1
    ):
        parser.error(
            "provide a DuckDB target as the final argument or --output, not both; or use --to FORMAT"
        )
    args.file = args.paths[0] if args.paths else None
    args.sql = None
    args.variant_skip_attribute = []
    _normalize_input(parser, args)
    _writer(parser, args, "jsonl" if args.output == "-" else "duckdb")
    if args.writer == "duckdb":
        args.writer = "nodes"
    elif args.recreate or args.schema != "main" or args.nodes != "nodes":
        parser.error("--recreate, --schema and --nodes require a DuckDB target")
    return parser, args


def _enrichment(kind: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=f"krang {kind}",
        allow_abbrev=False,
        description=(
            f"Add missing {kind} and links to a DuckDB file. "
            "Use --to or --output to export all occurrences read-only instead."
        ),
    )
    parser.add_argument("database", type=Path)
    table_options(parser, kind)
    parser.add_argument(
        "-o",
        "--output",
        help="export all occurrences to PATH or - for stdout without modifying DATABASE",
    )
    _formats(parser)
    parser.add_argument(
        "--recreate",
        action="store_true",
        help="rebuild definitions and links for all documents",
    )
    if kind == "variants":
        _skip_options(parser)
    args = parser.parse_args(argv)
    if kind == "variants":
        _normalize_skips(parser, args)
    skips = getattr(args, "variant_skip_attribute", [])
    external = args.output is not None or args.writer is not None
    if external:
        if args.recreate:
            parser.error("--recreate cannot be used with a read-only export")
        args.output = args.output or "-"
        _writer(
            parser, args, "duckdb" if args.output.lower().endswith(".db") else "jsonl"
        )
    try:
        tables = tables_from(args)
        source = args.database.resolve(strict=True)
        if not external:
            with duckdb.connect(str(source)) as db:
                enrich(db, tables, kind, skips=skips, recreate=args.recreate)
        else:
            target = _target(args.output)
            if target is not None and target.exists() and target.samefile(source):
                parser.error("output must not be the input database")
            with (
                destination(target, args.writer) as path,
                duckdb.connect(str(source), read_only=True) as db,
            ):
                export_enrichment(db, tables, kind, skips, args.writer, path)
            sys.stdout.flush()
    except BrokenPipeError:
        return _broken_pipe()
    except (OSError, ValueError, duckdb.Error) as exc:
        print(f"krang {kind}: {exc}", file=sys.stderr)
        return 1
    return 0


def _arguments(argv: list[str]) -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    parser = argparse.ArgumentParser(
        prog="krang",
        description=(
            "Use krang shred, krang pathways and krang variants for incremental DuckDB storage. "
            "Use krang shell for interactive SQL "
            "or krang explore DATABASE to browse the pathways in a DuckDB output."
        ),
        epilog=(
            "Formats default to file extensions, then XML/JSON detection and JSON Lines output. "
            "One-shot DuckDB output requires a new file. Use krang shred to append."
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
        "--sql",
        metavar="SELECT",
        help="SELECT document and optionally document_id; attach INPUT as src (read-only)",
    )
    _reader_options(parser)
    outputs = parser.add_argument_group("output")
    outputs.add_argument(
        "-o",
        "--output",
        metavar="PATH",
        help="file, - for stdout (default), or FOLDER/ for nodes, pathways and variants "
        "as Parquet",
    )
    formats = _formats(outputs)
    formats.add_argument(
        "--pathways",
        dest="writer",
        action="store_const",
        const="pathways",
        help="show each distinct pathway and variant with counts, instead of nodes",
    )
    formats.add_argument("--parquet", metavar="PATH", help=argparse.SUPPRESS)
    _skip_options(parser)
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
    if args.sql is not None and args.documents is not None:
        parser.error("choose either --sql or --documents to define document boundaries")
    _normalize_input(parser, args)
    _writer(parser, args)
    layered = ("duckdb", "parquet-folder", "pathways")
    if args.variant_skip_attribute and args.writer not in layered:
        parser.error(
            "--variant-skip-attribute requires DuckDB output, a Parquet folder or --pathways"
        )
    _normalize_skips(parser, args)
    return parser, args


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv.copy()
    if argv and argv[0] == "explore":
        from .explore import explore

        return explore(argv[1:])
    if argv and argv[0] in ("shell", "--shell"):
        from .shell import shell

        try:
            return shell(argv[1:])
        except (OSError, duckdb.Error) as exc:
            print(f"krang shell: {exc}", file=sys.stderr)
            return 1
    if argv and argv[0] in ("pathways", "variants"):
        return _enrichment(argv[0], argv[1:])
    if argv and argv[0] == "shred":
        parser, args = _shred_arguments(argv[1:])
    else:
        parser, args = _arguments(argv)
    source = Path(args.file) if args.file != "-" else None
    if source is None and args.sql is None:
        source = sys.stdin.buffer
    target = _target(args.output)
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
        with destination(target, args.writer) as path:
            database = str(path) if args.writer in ("duckdb", "nodes") else ":memory:"
            with (
                duckdb.connect(database) as db,
                document_query(
                    db,
                    source,
                    sql=args.sql,
                    format=args.reader,
                    column=args.column,
                    document_id_column=args.document_id_column,
                    single_document=args.single_document,
                    header=args.header,
                    preserve_whitespace=args.preserve_whitespace,
                    documents=args.documents,
                    namespaces=args.namespaces,
                    embedded=rules,
                    on_skip=_skip if rules else None,
                    variant_skip_attribute=args.variant_skip_attribute,
                    binary_text=args.writer in ("jsonl", "tree"),
                ) as query,
            ):
                if args.writer == "nodes":
                    append_nodes(
                        db,
                        tables_from(args),
                        query.sql,
                        query.params,
                        selected=query.selector is not None,
                        source_path=None if args.file == "-" else args.file,
                        source_ids=args.document_id_column is not None,
                        recreate=args.recreate,
                    )
                else:
                    export(db, query.sql, query.params, args.writer, path, _tree_line)
        sys.stdout.flush()
    except BrokenPipeError:
        return _broken_pipe()
    except (OSError, ValueError, ImportError, duckdb.Error) as exc:
        print(f"krang: {args.file}: {exc}", file=sys.stderr)
        return 1
    return 0
