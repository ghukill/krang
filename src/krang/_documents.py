"""Use an element tree for queries, but emit the original occurrences, not a reparse."""

from collections.abc import Iterable, Iterator
from dataclasses import replace
from xml.etree import ElementTree as ET

from ._model import Node, ShredError


def _tag(node: Node, html: bool) -> str:
    assert node.name is not None
    if html and node.namespace == "http://www.w3.org/1999/xhtml":
        return node.name
    return f"{{{node.namespace}}}{node.name}" if node.namespace else node.name


def _tree(nodes: list[Node], html: bool) -> tuple[ET.Element, dict[ET.Element, int]]:
    # The parsers have already handled XML validation, HTML recovery and names.
    # Only elements can be selected, but predicates may inspect other children.
    elements: dict[int, ET.Element] = {}
    for node in nodes:
        if node.kind == "element":
            el = ET.Element(_tag(node, html))
            elements[node.node_id] = el
            if node.parent_id:
                elements[node.parent_id].append(el)
        elif node.parent_id in elements:
            parent = elements[node.parent_id]
            if node.kind == "attribute":
                parent.set(_tag(node, html), str(node.value))
            elif node.kind == "text":
                if len(parent):
                    parent[-1].tail = str(node.value)
                else:
                    parent.text = str(node.value)
            elif node.kind == "comment":
                parent.append(ET.Comment(str(node.value)))
            elif node.kind == "processing-instruction":
                parent.append(ET.ProcessingInstruction(str(node.name), str(node.value)))
    return next(iter(elements.values())), {el: i for i, el in elements.items()}


def _xpath(root: ET.Element, selector: str, namespaces: dict[str, str]):
    import elementpath

    try:
        result = elementpath.select(
            root, selector, namespaces=namespaces, parser=elementpath.XPath1Parser
        )
    except (elementpath.ElementPathError, RecursionError, ValueError) as exc:
        raise ShredError(f"invalid XPath: {exc}") from exc
    if not isinstance(result, list):
        raise ShredError("XPath must select elements")
    return result


def _subtree(nodes: Iterator[Node], ancestors: Iterable[Node]) -> Iterator[Node]:
    root = next(nodes)
    # The envelope won't be emitted. Carry in-scope bindings onto the root.
    declarations = {}
    for ancestor in ancestors:
        declarations.update(ancestor.namespace_declarations or {})
    declarations.update(root.namespace_declarations or {})
    yield replace(
        root,
        node_id=1,
        parent_id=0,
        depth=1,
        position=1,
        namespace_declarations=declarations or None,
    )
    for node in nodes:
        if node.depth <= root.depth:
            break
        assert node.parent_id is not None
        yield replace(
            node,
            node_id=node.node_id - root.node_id + 1,
            parent_id=node.parent_id - root.node_id + 1,
            depth=node.depth - root.depth + 1,
        )


def select_elements(
    source: Iterable[Node], selector: str, *, html: bool, namespaces: dict[str, str]
) -> Iterator[Iterator[Node]]:
    nodes = list(source)  # Parser output starts at ID 1 (no document node).
    root, ids = _tree(nodes, html)
    declarations = nodes[ids[root] - 1].namespace_declarations or {}
    bindings = {k: v for k, v in declarations.items() if k}
    for element in _xpath(root, selector, bindings | namespaces):
        if not ET.iselement(element) or element not in ids:
            raise ShredError("XPath must select elements")
        start = ids[element]
        selected = nodes[start - 1]
        ancestors = []
        parent = selected.parent_id
        while parent:
            ancestors.append(nodes[parent - 1])
            parent = ancestors[-1].parent_id
        subtree = (nodes[i] for i in range(start - 1, len(nodes)))
        yield _subtree(subtree, reversed(ancestors))
