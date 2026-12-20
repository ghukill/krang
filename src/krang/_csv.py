"""Keep rows and cells positional; headers and types are consumer decisions."""

import csv
import io
from collections.abc import Iterable, Iterator

from ._model import _COLUMNS, Builder, Node, ShredError
from ._output import TextDestination, text_output, text_row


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


def _cell(value: object) -> object:
    if value is None:
        return r"\N"
    if isinstance(value, str) and value.startswith("\\"):
        return "\\" + value
    return value


def _write(nodes: Iterable[Node], destination: TextDestination, delimiter: str) -> None:
    try:
        with text_output(destination) as stream:
            writer = csv.writer(stream, delimiter=delimiter)
            writer.writerow(_COLUMNS)
            for node in nodes:
                writer.writerow(map(_cell, text_row(node)))
    except (csv.Error, UnicodeEncodeError) as exc:
        raise ShredError(f"cannot write delimited text: {exc}") from exc


def write_csv(nodes: Iterable[Node], destination: TextDestination) -> None:
    """Write a node header and comma-separated rows to a path or text stream."""
    _write(nodes, destination, ",")


def write_tsv(nodes: Iterable[Node], destination: TextDestination) -> None:
    """Write a node header and tab-separated rows to a path or text stream."""
    _write(nodes, destination, "\t")
