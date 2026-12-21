"""Keep rows and cells positional; headers and types are consumer decisions."""

import csv
import io
from collections.abc import Iterator

from ._model import Builder, Node, ShredError


def parse_csv(text: str) -> Iterator[Node]:
    return _parse(text, ",", "CSV")


def parse_tsv(text: str) -> Iterator[Node]:
    return _parse(text, "\t", "TSV")


def _parse(text: str, delimiter: str, label: str) -> Iterator[Node]:
    builder = Builder()
    yield builder.add("array")
    try:
        with io.StringIO(text, newline="") as stream:
            for row in csv.reader(stream, delimiter=delimiter, strict=True):
                yield builder.add("array", "item")
                for cell in row:
                    yield builder.add("string", "item", value=cell)
                builder.end()
    except csv.Error as exc:
        raise ShredError(f"invalid or unsupported {label}: {exc}") from exc
    builder.end()
