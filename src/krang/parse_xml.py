"""Incremental XML parsing. Expat exposes the original prefix and its binding."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from xml.parsers import expat

from .model import Builder, Node, ShredError

# Not a legal XML character, even inside a namespace URI.
_SEP = "\x1f"


def _name(expanded: str) -> dict[str, str | None]:
    if _SEP not in expanded:
        return {"name": expanded}
    uri, local, *prefix = expanded.split(_SEP)
    return {"name": local, "namespace": uri, "prefix": prefix[0] if prefix else None}


class _Handler:
    def __init__(self, preserve_whitespace: bool) -> None:
        self.preserve_whitespace = preserve_whitespace
        self.builder = Builder()
        self.nodes: list[Node] = []
        self.text: list[str] = []
        self.declarations: dict[str, str] = {}

    def declare(self, prefix: str | None, uri: str | None) -> None:
        # Empty prefix = default namespace; empty URI = undeclaration.
        self.declarations[prefix or ""] = uri or ""

    def flush_text(self) -> None:
        # Character data may span chunks, entities, and CDATA boundaries.
        if self.text:
            value = "".join(self.text)
            self.text.clear()
            # Filter whole nodes before assigning IDs. Only XML whitespace
            # counts; a nonbreaking space, for example, is content.
            if (
                not self.preserve_whitespace
                and "\n" in value
                and not value.strip(" \t\r\n")
            ):
                return
            self.nodes.append(self.builder.add("text", value=value))

    def start(self, name: str, attrs: dict[str, str]) -> None:
        self.flush_text()
        self.nodes.append(
            self.builder.add(
                "element",
                "child",
                **_name(name),
                namespace_declarations=self.declarations or None,
            )
        )
        self.declarations = {}
        for key, value in attrs.items():
            self.nodes.append(
                self.builder.add("attribute", "attribute", **_name(key), value=value)
            )

    def end(self, name: str) -> None:
        self.flush_text()
        self.builder.end()

    def comment(self, text: str) -> None:
        self.flush_text()
        self.nodes.append(self.builder.add("comment", value=text))

    def instruction(self, target: str, data: str) -> None:
        self.flush_text()
        self.nodes.append(
            self.builder.add("processing-instruction", name=target, value=data)
        )


def _reject_doctype(*args) -> None:
    raise ShredError("XML DOCTYPE declarations are not supported")


def parse_xml(
    chunks: Iterable[bytes | str], *, preserve_whitespace: bool = False
) -> Iterator[Node]:
    handler = _Handler(preserve_whitespace)
    parser = expat.ParserCreate(namespace_separator=_SEP)
    parser.namespace_prefixes = True
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = _reject_doctype
    parser.StartNamespaceDeclHandler = handler.declare
    parser.StartElementHandler = handler.start
    parser.EndElementHandler = handler.end
    parser.CharacterDataHandler = handler.text.append
    parser.CommentHandler = handler.comment
    parser.ProcessingInstructionHandler = handler.instruction
    try:
        for chunk in chunks:
            parser.Parse(chunk, False)
            yield from handler.nodes
            handler.nodes.clear()
        parser.Parse(b"", True)
        yield from handler.nodes
    except ShredError:
        raise
    except (expat.ExpatError, LookupError, ValueError) as exc:
        raise ShredError(f"invalid XML: {exc}") from exc
