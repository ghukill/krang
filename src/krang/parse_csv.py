"""Read CSV and TSV as named records or positional rows, always with string cells."""

import csv
import io
from collections.abc import Iterator
from typing import Literal

from .model import Builder, Node, ShredError


def parse_delimited(
    text: str, format: Literal["csv", "tsv"], *, header: bool
) -> Iterator[Node]:
    delimiter = "," if format == "csv" else "\t"
    builder = Builder()
    yield builder.add("array")
    try:
        with io.StringIO(text, newline="") as stream:
            rows = csv.reader(stream, delimiter=delimiter, strict=True)
            names = next(rows, []) if header else []
            for row in rows:
                yield builder.add("object" if header else "array", "item")
                for i, cell in enumerate(row):
                    if i < len(names):
                        yield builder.add("string", "member", name=names[i], value=cell)
                    else:
                        # Headerless input or an extra cell beyond the header.
                        yield builder.add("string", "item", value=cell)
                builder.end()
    except csv.Error as exc:
        raise ShredError(f"invalid or unsupported {format.upper()}: {exc}") from exc
    builder.end()
