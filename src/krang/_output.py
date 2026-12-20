"""Shared file publication and tabular representations of a node."""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from os import PathLike
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

from ._model import Node

TextDestination = str | PathLike[str] | TextIO


@contextmanager
def staged_file(path: Path, *, replace: bool = True) -> Generator[Path, None, None]:
    """Publish only after the whole shred and writer have finished successfully."""
    if path.exists():
        if not replace:
            raise FileExistsError(f"Refusing to overwrite existing file: {path}")
        if not path.is_file():
            raise OSError(f"Not a regular file: {path}")
    with TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "nodes"
        yield staged
        if replace:
            staged.replace(path)
        else:
            # Atomic create, even if another writer won the race during parsing.
            path.hardlink_to(staged)


@contextmanager
def text_output(destination: TextDestination) -> Generator[TextIO, None, None]:
    if isinstance(destination, (str, PathLike)):
        with (
            staged_file(Path(destination)) as path,
            path.open("w", encoding="utf-8", newline="") as stream,
        ):
            yield stream
    else:
        yield destination


def text_value(node: Node) -> str | None:
    # One physical type for XML text and every JSON scalar. Use kind to
    # interpret it, and never round or normalize a JSON number.
    if node.number_token is not None:
        return node.number_token
    if node.value is None or isinstance(node.value, str):
        return node.value
    if isinstance(node.value, bool):
        return "true" if node.value else "false"
    return str(node.value)


def text_row(node: Node) -> tuple:
    """In Node field order, with namespace maps encoded as JSON text."""
    row = node.to_dict()
    row["value"] = text_value(node)
    if node.namespace_declarations is not None:
        row["namespace_declarations"] = json.dumps(
            node.namespace_declarations, separators=(",", ":")
        )
    return tuple(row.values())
