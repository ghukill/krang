"""Preserve JSON member occurrences and original number tokens at decode time."""

from __future__ import annotations

import json
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation

from ._model import Builder, Node, Relationship, ShredError


class _Object(list):
    """Ordered (key, value) pairs, distinguishable from an array even when empty."""


class _Number(str):
    """A validated JSON number token, not a JSON string."""


class _Members(dict):
    """A JSONPath object with an occurrence-preserving walk, even for duplicate keys."""

    def __init__(self, pairs: list[tuple[str, object]]) -> None:
        super().__init__(pairs)
        self.pairs = pairs

    def items(self):
        return self.pairs


class _Float(float):
    """JSONPath compares native numbers. Shred the token, never the float."""

    token: str

    def __new__(cls, token: str):
        value = super().__new__(cls, token)
        value.token = token
        return value


def _query_int(token: str) -> int | _Float:
    # Ordinary integer tokens round trip through int, except -0.
    if token != "-0":
        try:
            return int(token)
        except ValueError:
            pass
    return _Float(token)


def _reject_constant(token: str) -> None:
    raise ShredError(f"invalid JSON number: {token}")


def _numeric_value(token: str) -> int | Decimal:
    # Decimal avoids binary rounding and Python's string-to-int digit limit.
    # Keep ordinary integers convenient and preserve the sign of negative zero.
    if token != "-0" and token.removeprefix("-").isdigit():
        try:
            return int(token)
        except ValueError:  # Valid integer, but longer than the interpreter limit.
            pass
    try:
        value = Decimal(token)
    except InvalidOperation as exc:
        raise ShredError("JSON number outside Python Decimal's exponent range") from exc
    if not value.is_finite():  # InvalidOperation trap disabled by the caller.
        raise ShredError("JSON number outside Python Decimal's exponent range")
    return value


def _decode(data: str | bytes, *, query: bool = False):
    if isinstance(data, str):
        data = data.removeprefix("\ufeff")
    try:
        return json.loads(
            data,
            object_pairs_hook=_Members if query else _Object,
            parse_int=_query_int if query else _Number,
            parse_float=_Float if query else _Number,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise ShredError(f"invalid or unsupported JSON: {exc}") from exc


def parse_json(data: str | bytes) -> Iterator[Node]:
    return _walk(_decode(data))


def select_json(data: str | bytes, selector: str) -> Iterator[Iterator[Node]]:
    import jsonpath_rfc9535 as jsonpath
    from jsonpath_rfc9535.selectors import NameSelector

    class Occurrences(NameSelector):
        def resolve(self, node):
            obj = node.value
            if isinstance(obj, _Members) and len(obj) != len(obj.pairs):
                for key, value in obj.pairs:
                    if key == self.name:
                        yield node.new_child(value, key, node)
            else:
                yield from super().resolve(node)

    root = _decode(data, query=True)
    del data
    try:
        query = jsonpath.compile(selector)
        # A named step, like a wildcard, must visit every matching occurrence.
        for segment in query.segments:
            segment.selectors = tuple(
                Occurrences(env=s.env, token=s.token, name=s.name)
                if isinstance(s, NameSelector)
                else s
                for s in segment.selectors
            )
        for match in query.finditer(root):
            yield _walk(match.value)
    except (jsonpath.JSONPathError, RecursionError, ValueError) as exc:
        raise ShredError(f"invalid JSONPath: {exc}") from exc


def _walk(root: object) -> Iterator[Node]:
    # Walk iteratively so yielding a deeply nested value doesn't recurse again.
    builder = Builder()
    stack: list[tuple[Relationship, Iterator]] = [("child", iter([(None, root)]))]
    while stack:
        relationship, siblings = stack[-1]
        try:
            name, item = next(siblings)
        except StopIteration:
            stack.pop()
            if stack:
                builder.end()
            continue

        if isinstance(item, (_Object, _Members)):
            yield builder.add("object", relationship, name=name)
            stack.append(
                ("member", iter(item.pairs if isinstance(item, _Members) else item))
            )
        elif isinstance(item, list):
            yield builder.add("array", relationship, name=name)
            stack.append(("item", ((None, child) for child in item)))
        elif isinstance(item, (_Number, _Float)) or type(item) is int:
            token = item.token if isinstance(item, _Float) else str(item)
            yield builder.add(
                "number",
                relationship,
                name=name,
                value=_numeric_value(token),
                number_token=token,
            )
        elif item is None:
            yield builder.add("null", relationship, name=name)
        elif isinstance(item, bool):
            yield builder.add("boolean", relationship, name=name, value=item)
        else:
            yield builder.add("string", relationship, name=name, value=item)
