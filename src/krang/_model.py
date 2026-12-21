"""Document-local occurrences and structural paths, independent of the parser."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, fields
from decimal import Decimal
from typing import Literal, NamedTuple

Format = Literal["xml", "json", "csv", "tsv", "html", "yaml", "toml"]
Kind = Literal[
    "document",
    "doctype",
    "element",
    "attribute",
    "text",
    "comment",
    "processing-instruction",
    "object",
    "array",
    "string",
    "number",
    "boolean",
    "null",
    "mapping",
    "pair",
    "scalar",
    "alias",
    "toml-integer",
    "toml-float",
    "toml-date",
    "toml-time",
    "toml-datetime",
]
Relationship = Literal[
    "child", "attribute", "member", "item", "key", "value", "embedded"
]


class ShredError(ValueError):
    """The input could not be read as one supported document."""


@dataclass(frozen=True, slots=True)
class Node:
    """One occurrence. Node IDs start at zero; document IDs and positions at one."""

    node_id: int
    parent_id: int | None
    relationship: Relationship | None
    position: int | None
    depth: int
    kind: Kind
    name: str | None = None
    value: str | bool | int | Decimal | None = None
    number_token: str | None = None
    namespace: str | None = None
    prefix: str | None = None
    namespace_declarations: dict[str, str] | None = None
    document_id: int = 1

    def to_dict(self) -> dict:
        """A shallow row, retaining Python numeric types."""
        return {key: getattr(self, key) for key in _COLUMNS}

    def to_json(self) -> str:
        """One JSON Lines record. Never round a number through float."""
        row = self.to_dict()
        if self.number_token is None:
            return json.dumps(row, separators=(",", ":"))
        # Only splice a numeric literal, even for manually constructed nodes.
        # Keep a string copy too, in case a downstream reader rounds the number.
        if not _NUMBER.fullmatch(self.number_token):
            raise ValueError("invalid JSON number token")
        del row["value"]
        prefix = json.dumps(row, separators=(",", ":"))
        return prefix[:-1] + ',"value":' + self.number_token + "}"


_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_COLUMNS = tuple(f.name for f in fields(Node))


class Step(NamedTuple):
    """One structural step, independent of occurrence, position, and value."""

    relationship: Relationship
    kind: Kind
    name: str | None
    namespace: str | None


def with_paths(nodes: Iterable[Node]) -> Iterator[tuple[Node, tuple[Step, ...]]]:
    """Pair each node of a complete, unfiltered shred with its structural path."""
    path: list[Step] = []
    for node in nodes:
        if node.relationship is None:
            path.clear()
        else:
            del path[node.depth - 1 :]
            path.append(Step(node.relationship, node.kind, node.name, node.namespace))
        yield node, tuple(path)


@dataclass(slots=True)
class _Parent:
    node_id: int
    children: int = 0


class Builder:
    """Shared preorder numbering. Only open containers need to stay in memory."""

    def __init__(self) -> None:
        self._parents = [_Parent(0)]
        self._next_id = 1

    def add(
        self, kind: Kind, relationship: Relationship = "child", **properties
    ) -> Node:
        parent = self._parents[-1]
        position = None
        # A YAML pair has exactly one key and one value. Attributes never
        # occupy content positions. All other siblings share one sequence.
        if relationship in ("key", "value"):
            position = 1
        elif relationship != "attribute":
            parent.children += 1
            position = parent.children
        node = Node(
            self._next_id,
            parent.node_id,
            relationship,
            position,
            len(self._parents),
            kind,
            **properties,
        )
        self._next_id += 1
        if kind in (
            "element",
            "doctype",
            "object",
            "array",
            "mapping",
            "pair",
            "scalar",
        ):
            self._parents.append(_Parent(node.node_id))
        return node

    def end(self) -> None:
        self._parents.pop()
