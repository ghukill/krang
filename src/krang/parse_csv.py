"""Read CSV and TSV as named records or positional rows, always with string cells."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from .model import Builder, Node, ShredError


def read_rows(lines: Iterable[str], format: str) -> Iterator[list[str]]:
    try:
        delimiter = "," if format == "csv" else "\t"
        yield from csv.reader(lines, delimiter=delimiter, strict=True)
    except csv.Error as exc:
        raise ShredError(f"invalid {format.upper()}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class DelimitedRow:
    names: list[str] | None
    cells: list[str]

    def nodes(self, parent: Builder | None = None) -> Iterator[Node]:
        builder = parent or Builder()
        yield builder.add(
            "object" if self.names is not None else "array",
            "item" if parent else "child",
        )
        for i, cell in enumerate(self.cells):
            if self.names is not None and i < len(self.names):
                yield builder.add("string", "member", name=self.names[i], value=cell)
            else:
                # Headerless input or an extra cell beyond the header.
                yield builder.add("string", "item", value=cell)
        builder.end()


def parse_delimited(text: str, format: str, *, header: bool) -> Iterator[Node]:
    """A whole delimited document, e.g. an embedded document or Parquet payload."""
    builder = Builder()
    yield builder.add("array")
    with io.StringIO(text, newline="") as stream:
        rows = read_rows(stream, format)
        names = next(rows, []) if header else None
        for cells in rows:
            yield from DelimitedRow(names, cells).nodes(builder)
    builder.end()
