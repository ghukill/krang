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


def parse_json(data: str | bytes) -> Iterator[Node]:
    if isinstance(data, str):
        data = data.removeprefix("\ufeff")
    try:
        root = json.loads(
            data,
            object_pairs_hook=_Object,
            parse_int=_Number,
            parse_float=_Number,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise ShredError(f"invalid or unsupported JSON: {exc}") from exc

    del data  # The decoded representation is enough for the walk.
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

        if isinstance(item, _Object):
            yield builder.add("object", relationship, name=name)
            stack.append(("member", iter(item)))
        elif isinstance(item, list):
            yield builder.add("array", relationship, name=name)
            stack.append(("item", ((None, child) for child in item)))
        elif isinstance(item, _Number):
            token = str(item)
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
