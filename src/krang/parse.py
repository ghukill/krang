from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from itertools import chain
from typing import Protocol, cast, get_args

from .documents import select_elements
from .embedded import Rule, decode, index_rules
from .model import Format, Node, ShredError, Step, with_paths
from .parse_csv import DelimitedRow, parse_delimited
from .parse_html import parse_html
from .parse_json import parse_json, select_json
from .parse_toml import parse_toml
from .parse_xml import parse_xml
from .parse_yaml import parse_yaml


class _Reader(Protocol):
    def read(self, size: int, /) -> str | bytes: ...


Input = str | bytes | _Reader
_TEXT_PARSERS = {
    "html": parse_html,
    "toml": parse_toml,
    "yaml": parse_yaml,
}
_Skip = Callable[[int, str], None]
_CHUNK_SIZE = 64 * 1024


@dataclass(frozen=True, slots=True, kw_only=True)
class ParseOptions:
    """Format settings shared by the outer document and all embedded documents."""

    header: bool = True
    preserve_whitespace: bool = False


def _chunks(source: Input) -> Iterator[bytes | str]:
    if isinstance(source, (str, bytes)):
        for start in range(0, len(source), _CHUNK_SIZE):
            yield source[start : start + _CHUNK_SIZE]
    else:
        # read1 avoids waiting for a full buffer when reading a pipe.
        read = getattr(source, "read1", None) or getattr(source, "read", None)
        if not callable(read):
            raise TypeError(
                "expected document text, bytes, a path, or a readable stream"
            )
        while chunk := read(_CHUNK_SIZE):
            yield chunk


def _read_all(chunks: Iterator[bytes | str]) -> str | bytes:
    # A stream is either text or binary throughout.
    first = next(chunks, b"")
    parts = chain([first], chunks)
    if isinstance(first, str):
        return "".join(cast(Iterator[str], parts))
    return b"".join(cast(Iterator[bytes], parts))


def read_stream(source: _Reader) -> str | bytes:
    """Collect a caller-owned stream into one value to bind in DuckDB."""
    return _read_all(_chunks(source))


def _detect(chunks: Iterator[bytes | str]) -> tuple[Format, Iterator[bytes | str]]:
    # Look past whitespace, BOM bytes and UTF-16/32 padding, even across short
    # reads. Replay the input unchanged: the actual decoder validates encoding.
    prefix = []
    for chunk in chunks:
        prefix.append(chunk)
        if isinstance(chunk, bytes):
            head = chunk.lstrip(b" \t\r\n\x00\xef\xbb\xbf\xff\xfe")
            xml = head.startswith(b"<")
        else:
            head = chunk.lstrip(" \t\r\n\ufeff")
            xml = head.startswith("<")
        if head:
            return ("xml" if xml else "json"), chain(prefix, chunks)
    raise ShredError("empty document")


def _documents(
    source: Input,
    format: Format | None,
    selector: str | None,
    namespaces: dict[str, str],
    options: ParseOptions,
) -> Iterator[Iterator[Node]]:
    chunks = _chunks(source)
    if format is None:
        format, chunks = _detect(chunks)
    elif format not in get_args(Format):
        raise ValueError(f"unknown format: {format!r}")

    if selector is not None and format not in ("xml", "json", "html"):
        raise ShredError("document selection requires XML, JSON or HTML input")
    if format == "xml":
        nodes = parse_xml(chunks, preserve_whitespace=options.preserve_whitespace)
    elif format == "json":
        if selector is not None:
            yield from select_json(_read_all(chunks), selector)
            return
        nodes = parse_json(_read_all(chunks))
    else:
        data = _read_all(chunks)
        try:
            text = (
                data.decode("utf-8-sig")
                if isinstance(data, bytes)
                else data.removeprefix("\ufeff")
            )
        except UnicodeDecodeError as exc:
            raise ShredError(f"invalid UTF-8 for {format}: {exc}") from exc
        if format in ("csv", "tsv"):
            nodes = parse_delimited(text, format, header=options.header)
        else:
            nodes = _TEXT_PARSERS[format](text)

    if selector is None:
        yield nodes
    else:
        yield from select_elements(
            nodes, selector, html=format == "html", namespaces=namespaces
        )


def _expand(
    nodes: Iterable[Node],
    rules: dict[tuple[Step, ...], Rule],
    on_skip: _Skip | None,
    options: ParseOptions,
    parent: Node | None = None,
) -> Iterator[Node]:
    # Each parser numbers a local preorder. Only the open ancestry is needed
    # to rebase parent links after inserting a variable number of descendants.
    ids: list[int] = []
    next_id = parent.node_id + 1 if parent else 0
    base_depth = parent.depth + 1 if parent else 0
    for node, path in with_paths(nodes):
        del ids[node.depth :]
        if parent and node.depth == 0:
            current = replace(
                node,
                node_id=next_id,
                parent_id=parent.node_id,
                relationship="embedded",
                position=1,
                depth=base_depth,
            )
        elif node.node_id != next_id:
            current = replace(
                node, node_id=next_id, parent_id=ids[-1], depth=base_depth + node.depth
            )
        else:
            current = node
        yield current
        ids.append(next_id)
        next_id += 1
        rule = rules.get(path)
        if not rule or not isinstance(current.value, str):
            continue
        try:
            # Don't publish a prefix if the last byte invalidates this child.
            data = decode(current.value, rule.handlers)
            parsed = list(
                iter_nodes(
                    data,
                    format=rule.format,
                    header=options.header,
                    preserve_whitespace=options.preserve_whitespace,
                )
            )
        except ShredError as exc:
            if on_skip is not None:
                on_skip(current.node_id, str(exc))
            continue
        for child in _expand(
            parsed, index_rules(rule.nested), on_skip, options, current
        ):
            yield child
            next_id = child.node_id + 1
        del parsed


def iter_nodes(
    source: Input,
    *,
    format: Format | None = None,
    embedded: Iterable[Rule] = (),
    on_skip: _Skip | None = None,
    preserve_whitespace: bool = False,
    header: bool = True,
) -> Iterator[Node]:
    """Internal parser iterator for one input. No DuckDB calls, even when nested."""
    rules = index_rules(embedded)
    options = ParseOptions(header=header, preserve_whitespace=preserve_whitespace)
    for nodes in _shreds(source, format, None, {}, rules, on_skip, options):
        yield from nodes


def _shreds(
    source: Input | DelimitedRow,
    format: Format | None,
    selector: str | None,
    namespaces: dict[str, str],
    rules: dict[tuple[Step, ...], Rule],
    on_skip: _Skip | None,
    options: ParseOptions,
) -> Iterator[Iterator[Node]]:
    """Keep document boundaries outside Node; expand embeddings after selection."""
    groups = (
        (source.nodes(),)
        if isinstance(source, DelimitedRow)
        else _documents(source, format, selector, namespaces, options)
    )
    for content in groups:
        nodes = chain((Node(0, None, None, None, 0, "document"),), content)
        if rules:
            nodes = _expand(nodes, rules, on_skip, options)
        yield nodes
