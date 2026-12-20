"""Consume YAML syntax events, without constructing objects or expanding aliases."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ._model import Builder, Node, Relationship, ShredError


def parse_yaml(text: str) -> Iterator[Node]:
    try:
        import yaml
        from yaml import events as ev
    except ImportError as exc:
        raise ImportError("YAML parsing requires krang[yaml]") from exc

    stream = iter(yaml.parse(text, Loader=yaml.SafeLoader))
    builder = Builder()

    def visit(event: Any, rel: Relationship) -> Iterator[Node]:
        if isinstance(event, ev.AliasEvent):
            yield builder.add("alias", rel, value=event.anchor)
            return
        if isinstance(event, ev.ScalarEvent):
            yield builder.add("scalar", rel, value=event.value)
        elif isinstance(event, ev.SequenceStartEvent):
            yield builder.add("array", rel)
        elif isinstance(event, ev.MappingStartEvent):
            yield builder.add("mapping", rel)
        else:
            raise ShredError("unexpected YAML event")
        for name in ("anchor", "tag", "style"):
            value = getattr(event, name, None)
            if value is not None:
                yield builder.add("attribute", "attribute", name=name, value=value)
        if isinstance(event, ev.SequenceStartEvent):
            for item in stream:
                if isinstance(item, ev.SequenceEndEvent):
                    break
                yield from visit(item, "item")
        elif isinstance(event, ev.MappingStartEvent):
            # Keys need their own occurrences: a sequence can itself be a key.
            for key in stream:
                if isinstance(key, ev.MappingEndEvent):
                    break
                yield builder.add("pair", "item")
                yield from visit(key, "key")
                yield from visit(next(stream), "value")
                builder.end()
        builder.end()

    try:
        next(stream)  # StreamStartEvent
        if not isinstance(next(stream), ev.DocumentStartEvent):
            raise ShredError("expected one YAML document")
        yield from visit(next(stream), "child")
        if not isinstance(next(stream), ev.DocumentEndEvent) or not isinstance(
            next(stream), ev.StreamEndEvent
        ):
            raise ShredError("expected one YAML document, not a stream")
    except ShredError:
        raise
    except (yaml.YAMLError, RecursionError, ValueError, OverflowError) as exc:
        raise ShredError(f"invalid or unsupported YAML: {exc}") from exc
