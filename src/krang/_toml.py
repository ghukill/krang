"""Walk TOML source occurrences, rather than a merged dictionary of tables."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from ._model import Builder, Kind, Node, Relationship, ShredError


def parse_toml(text: str) -> Iterator[Node]:
    try:
        import tomlkit
        from tomlkit import items
        from tomlkit.exceptions import TOMLKitError
    except ImportError as exc:
        raise ImportError("TOML parsing requires krang[toml]") from exc

    builder = Builder()
    tokens: dict[type, Kind] = {
        items.Integer: "toml-integer",
        items.Float: "toml-float",
        items.Date: "toml-date",
        items.Time: "toml-time",
        items.DateTime: "toml-datetime",
    }

    def table(entries: Iterable, rel: Relationship, name: str | None) -> Iterator[Node]:
        yield builder.add("object", rel, name=name)
        for key, item in entries:
            if key is not None:  # Comments and whitespace aren't assignments.
                yield from visit(item, "member", key.key)
        builder.end()

    def visit(item: Any, rel: Relationship, name: str | None = None) -> Iterator[Node]:
        if isinstance(item, (items.Table, items.InlineTable)):
            yield from table(item.value.body, rel, name)
        elif isinstance(item, (items.Array, items.AoT)):
            yield builder.add("array", rel, name=name)
            for child in item:
                yield from visit(child, "item")
            builder.end()
        elif isinstance(item, items.String):
            yield builder.add("string", rel, name=name, value=str(item))
        elif isinstance(item, items.Bool):
            yield builder.add("boolean", rel, name=name, value=item.unwrap())
        elif type(item) in tokens:
            # e.g. 0xFF, nan, 1_000 and fractional seconds aren't JSON numbers.
            yield builder.add(
                tokens[type(item)], rel, name=name, value=item.as_string()
            )
        else:
            raise ShredError(f"unsupported TOML item: {type(item).__name__}")

    try:
        yield from table(tomlkit.parse(text).body, "child", None)
    except (TOMLKitError, RecursionError, ValueError, OverflowError) as exc:
        raise ShredError(f"invalid or unsupported TOML: {exc}") from exc
