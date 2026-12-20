"""Keep rows and cells positional; headers and types are consumer decisions."""

import csv
import io
from collections.abc import Iterator

from ._model import Builder, Node, ShredError


def parse_csv(text: str) -> Iterator[Node]:
    builder = Builder()
    yield builder.add("array")
    try:
        with io.StringIO(text, newline="") as stream:
            for row in csv.reader(stream, strict=True):
                yield builder.add("array", "item")
                for cell in row:
                    yield builder.add("string", "item", value=cell)
                builder.end()
    except csv.Error as exc:
        raise ShredError(f"invalid or unsupported CSV: {exc}") from exc
    builder.end()
