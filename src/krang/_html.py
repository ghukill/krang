"""Walk the HTML5 tree directly: HTML names and comments need not be legal XML."""

from __future__ import annotations

from collections.abc import Iterator
from xml.dom import XMLNS_NAMESPACE

from ._model import Builder, Node, ShredError


def parse_html(text: str) -> Iterator[Node]:
    try:
        import html5lib
    except ImportError as exc:
        raise ImportError("HTML parsing requires krang[html]") from exc

    builder = Builder()
    try:
        with html5lib.parse(text, treebuilder="dom") as dom:
            dom.normalize()  # Coalesce adjacent text, including entity expansions.
            stack = list(reversed(dom.childNodes))
            while stack:
                el = stack.pop()
                if el is None:
                    builder.end()
                elif el.nodeType == el.ELEMENT_NODE:
                    attrs = list(el.attributes.values())
                    declarations = {
                        a.localName if a.prefix else "": a.value
                        for a in attrs
                        if a.namespaceURI == XMLNS_NAMESPACE
                    }
                    yield builder.add(
                        "element",
                        name=el.tagName,
                        namespace=el.namespaceURI,
                        namespace_declarations=declarations or None,
                    )
                    for a in attrs:
                        if a.namespaceURI != XMLNS_NAMESPACE:
                            yield builder.add(
                                "attribute",
                                "attribute",
                                name=a.localName if a.prefix else a.name,
                                namespace=a.namespaceURI,
                                prefix=a.prefix,
                                value=a.value,
                            )
                    stack.append(None)
                    stack.extend(reversed(el.childNodes))
                elif el.nodeType == el.TEXT_NODE:
                    yield builder.add("text", value=el.data)
                elif el.nodeType == el.COMMENT_NODE:
                    yield builder.add("comment", value=el.data)
                elif el.nodeType == el.DOCUMENT_TYPE_NODE:
                    yield builder.add("doctype", name=el.name)
                    for name in ("publicId", "systemId"):
                        value = getattr(el, name)
                        if value is not None:
                            yield builder.add(
                                "attribute", "attribute", name=name, value=value
                            )
                    builder.end()
    except (ValueError, RecursionError) as exc:
        raise ShredError(f"invalid or unsupported HTML: {exc}") from exc
