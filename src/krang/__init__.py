"""Shred a single XML or JSON document into addressable occurrences."""

from ._model import Node, ShredError, Step, with_paths
from ._shred import shred

__all__ = ["Node", "ShredError", "Step", "shred", "with_paths"]
