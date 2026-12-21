from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from itertools import chain
from os import PathLike
from typing import Protocol, cast, get_args

from ._csv import parse_csv, parse_tsv
from ._documents import select_elements
from ._embedded import Rule, decode, index_rules
from ._html import parse_html
from ._json import parse_json, select_json
from ._model import Format, Node, ShredError, Step, with_paths
from ._toml import parse_toml
from ._xml import parse_xml
from ._yaml import parse_yaml


class _Reader(Protocol):
    def read(self, size: int, /) -> str | bytes: ...


Source = str | bytes | PathLike | _Reader
_TEXT_PARSERS = {
    "csv": parse_csv,
    "tsv": parse_tsv,
    "html": parse_html,
    "toml": parse_toml,
    "yaml": parse_yaml,
}
_Skip = Callable[[int, str], None]
_CHUNK_SIZE = 64 * 1024


def _chunks(source: str | bytes | _Reader) -> Iterator[bytes | str]:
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
    source: str | bytes | _Reader, format: Format | None, selector: str | None
) -> Iterator[Iterator[Node]]:
    chunks = _chunks(source)
    if format is None:
        format, chunks = _detect(chunks)
    elif format not in get_args(Format):
        raise ValueError(f"unknown format: {format!r}")

    if selector is not None and format not in ("xml", "json", "html"):
        raise ShredError("document selection requires XML, JSON or HTML input")
    if format == "xml":
        nodes = parse_xml(chunks)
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
        nodes = _TEXT_PARSERS[format](text)

    if selector is None:
        yield nodes
    else:
        yield from select_elements(nodes, selector, html=format == "html")


def _expand(
    nodes: Iterable[Node],
    rules: dict[tuple[Step, ...], Rule],
    on_skip: _Skip | None,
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
            parsed = list(shred(data, format=rule.format))
        except ShredError as exc:
            if on_skip is not None:
                on_skip(current.node_id, str(exc))
            continue
        for child in _expand(parsed, index_rules(rule.nested), on_skip, current):
            yield child
            next_id = child.node_id + 1
        del parsed


def shred(
    source: Source,
    *,
    format: Format | None = None,
    documents: str | None = None,
    embedded: Iterable[Rule] = (),
    on_skip: _Skip | None = None,
) -> Iterator[Node]:
    """Yield one preorder per document, each starting with document node 0.

    With documents, select XML elements by XPath, JSON values by JSONPath,
    or HTML elements by CSS. Matches have consecutive document_id values
    starting at 1. Zero matches raise ShredError. Rules apply within each match.

    Strings and bytes are literal documents. Pass a Path or an open stream for
    files. Auto-detection distinguishes only XML and JSON. Explicit embedded
    rules retain the original scalar and insert a child document on success.
    On an invalid embedding, call on_skip(node_id, reason) if supplied.
    Consume to exhaustion: errors in the outer document are never skipped.
    """
    if isinstance(source, PathLike):
        with open(source, "rb") as stream:
            yield from shred(
                stream,
                format=format,
                documents=documents,
                embedded=embedded,
                on_skip=on_skip,
            )
        return
    rules = index_rules(embedded)
    if documents is not None and not documents.strip():
        raise ShredError("empty documents selector")
    document_id = 0
    for document_id, content in enumerate(_documents(source, format, documents), 1):
        nodes = chain((Node(0, None, None, None, 0, "document"),), content)
        expanded = _expand(nodes, rules, on_skip) if rules else nodes
        for node in expanded:
            yield node if document_id == 1 else replace(node, document_id=document_id)
    if not document_id:
        raise ShredError(f"no documents matched {documents!r}")
