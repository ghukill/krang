"""Use an element tree for queries, but emit the original occurrences, not a reparse."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import replace
from itertools import groupby
from xml.etree import ElementTree as ET

from ._model import Node, ShredError


def _tag(node: Node) -> str:
    assert node.name is not None
    return f"{{{node.namespace}}}{node.name}" if node.namespace else node.name


def _tree(nodes: list[Node]) -> tuple[ET.Element, dict[ET.Element, int]]:
    # The parsers have already handled XML validation, HTML recovery and names.
    # Only elements can be selected, but predicates may inspect other children.
    elements: dict[int, ET.Element] = {}
    for node in nodes:
        if node.kind == "element":
            el = ET.Element(_tag(node))
            elements[node.node_id] = el
            if node.parent_id:
                elements[node.parent_id].append(el)
        elif node.parent_id in elements:
            parent = elements[node.parent_id]
            if node.kind == "attribute":
                parent.set(_tag(node), str(node.value))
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


def _css(root: ET.Element, selector: str) -> Iterator[ET.Element]:
    import cssselect2

    try:
        tree = cssselect2.ElementWrapper.from_html_root(root)
        for match in tree.query_all(selector):
            yield match.etree_element
    except (cssselect2.SelectorError, RecursionError, SyntaxError, ValueError) as exc:
        raise ShredError(f"invalid CSS selector: {exc}") from exc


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


def _stream_path(source: Iterable[Node], steps: list[str]) -> Iterator[Iterator[Node]]:
    # An absolute child path can never select overlapping subtrees. Group the
    # preorder by matched root, consuming each group before reading the next.
    path: list[Node] = []
    selected = None

    def group(node: Node) -> int | None:
        nonlocal selected
        if node.depth <= len(steps):
            selected = None
            del path[node.depth - 1 :]
            if node.kind == "element":
                path.append(node)
                if len(path) == len(steps) and all(
                    name == "*" or name == _tag(el) for name, el in zip(steps, path)
                ):
                    selected = node.node_id
        return selected

    for match, group_nodes in groupby(source, group):
        if match is not None:
            yield _subtree(group_nodes, path[:-1])


def select_elements(
    source: Iterable[Node], selector: str, *, html: bool
) -> Iterator[Iterator[Node]]:
    if not html and re.fullmatch(r"(?:/(?:[A-Za-z_][\w.-]*|\*))+", selector):
        yield from _stream_path(source, selector[1:].split("/"))
        return
    nodes = list(source)  # Parser output starts at ID 1 (no document node).
    root, ids = _tree(nodes)
    if html:
        matches = _css(root, selector)
    else:
        declarations = nodes[ids[root] - 1].namespace_declarations or {}
        namespaces = {k: v for k, v in declarations.items() if k}
        matches = _xpath(root, selector, namespaces)
    for element in matches:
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
