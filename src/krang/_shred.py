from __future__ import annotations

from collections.abc import Iterator
from itertools import chain
from os import PathLike
from typing import Literal, Protocol, cast

from ._json import parse_json
from ._model import Node, ShredError
from ._xml import parse_xml


class _Reader(Protocol):
    def read(self, size: int, /) -> str | bytes: ...


Source = str | bytes | PathLike | _Reader
Format = Literal["xml", "json"]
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


def shred(source: Source, *, format: Format | None = None) -> Iterator[Node]:
    """Yield nodes in preorder for one document, starting with document node 0.

    Strings and bytes are literal documents. Use a pathlib.Path for a filename
    or pass an open binary or text stream. Caller-owned streams stay open.
    Format is detected from content unless specified as 'xml' or 'json'.
    Consume to exhaustion to check for errors, including trailing input.
    """
    if isinstance(source, PathLike):
        with open(source, "rb") as stream:
            yield from shred(stream, format=format)
        return

    chunks = _chunks(source)
    if format is None:
        format, chunks = _detect(chunks)
    elif format not in ("xml", "json"):
        raise ValueError("format must be 'xml' or 'json'")

    yield Node(0, None, None, None, 0, "document")
    if format == "xml":
        yield from parse_xml(chunks)
    else:
        yield from parse_json(_read_all(chunks))
