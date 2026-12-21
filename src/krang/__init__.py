"""Shred a structured document into addressable occurrences."""

from ._duckdb import register_udf
from ._embedded import Rule
from ._model import Format, Node, ShredError, Step
from ._pipeline import shred, with_paths

__all__ = [
    "Format",
    "Node",
    "Rule",
    "ShredError",
    "Step",
    "register_udf",
    "shred",
    "with_paths",
]
