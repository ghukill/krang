"""Shared file publication and tabular representations of a node."""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from ._model import Node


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
def staged_folder(path: Path) -> Generator[Path, None, None]:
    """Publish a new folder of files together, or nothing at all."""
    if path.exists() and not (path.is_dir() and not any(path.iterdir())):
        raise FileExistsError(f"Refusing to overwrite existing path: {path}")
    with TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "layers"
        staged.mkdir()
        yield staged
        # Fails if another writer filled the folder in the meantime.
        staged.rename(path)


def display(value: object) -> str:
    # Show real multilingual text, but still escape controls and lone surrogates.
    text = json.dumps(value, ensure_ascii=False)
    return text.encode("utf-8", errors="backslashreplace").decode("utf-8")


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
