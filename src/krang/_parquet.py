"""Optional Parquet serialization of the same node stream as JSON Lines."""

from __future__ import annotations

from collections.abc import Iterable
from itertools import islice
from operator import attrgetter
from os import PathLike
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from typing import BinaryIO

from ._model import Node, ShredError


def _value(node: Node) -> str | None:
    # Parquet needs one physical type for XML text and every JSON scalar. Use
    # kind to interpret it, and never round or normalize a JSON number.
    if node.number_token is not None:
        return node.number_token
    if node.value is None or isinstance(node.value, str):
        return node.value
    if isinstance(node.value, bool):
        return "true" if node.value else "false"
    return str(node.value)


def write_parquet(
    nodes: Iterable[Node],
    destination: str | PathLike[str] | BinaryIO,
    *,
    row_group_size: int = 100_000,
) -> None:
    """Write one shred in order, with Zstandard compression and v2 data pages.

    Requires krang[parquet]. Local paths are replaced atomically on success.
    Binary streams remain open; copying starts only after the shred completes.
    """
    if row_group_size < 1:
        raise ValueError("row_group_size must be positive")

    # A writer can finalize a readable prefix even when parsing failed. Stage
    # the file beside the destination (or in temp storage for a binary sink).
    parent = None
    if isinstance(destination, (str, PathLike)):
        path = Path(destination)
        if path.exists() and not path.is_file():
            raise OSError(f"Not a regular file: {path}")
        parent = path.parent
    with TemporaryDirectory(dir=parent) as tmp:
        staged = Path(tmp) / "nodes.parquet"
        _write_file(nodes, staged, row_group_size)
        if isinstance(destination, (str, PathLike)):
            staged.replace(destination)
        else:
            with staged.open("rb") as src:
                copyfileobj(src, destination)


def _write_file(nodes: Iterable[Node], path: Path, row_group_size: int) -> None:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise ImportError(
            "Parquet output requires PyArrow; install 'krang[parquet]'"
        ) from exc

    text = pa.string()
    schema = pa.schema(
        [
            ("node_id", pa.int64()),
            ("parent_id", pa.int64()),
            ("relationship", text),
            ("position", pa.int64()),
            ("depth", pa.int32()),
            ("kind", text),
            ("name", text),
            ("value", text),
            ("number_token", text),
            ("namespace", text),
            ("prefix", text),
            ("namespace_declarations", pa.map_(text, text)),
        ]
    )
    getters = [_value if name == "value" else attrgetter(name) for name in schema.names]
    iterator = iter(nodes)
    try:
        with pq.ParquetWriter(
            path,
            schema,
            version="2.6",
            data_page_version="2.0",
            compression="zstd",
            compression_level=3,
        ) as writer:
            while batch := list(islice(iterator, row_group_size)):
                columns = [
                    pa.array(list(map(get, batch)), type=field.type)
                    for field, get in zip(schema, getters)
                ]
                table = pa.Table.from_arrays(columns, schema=schema)
                writer.write_table(table, row_group_size=row_group_size)
                del table, columns, batch  # Release before collecting the next group.
    except UnicodeEncodeError as exc:
        raise ShredError("Parquet strings must be valid UTF-8") from exc
    except pa.ArrowException as exc:
        raise ShredError(f"cannot write Parquet: {exc}") from exc
