"""Shred a structured document into addressable occurrences."""

from .embedded import Rule
from .model import Format, Node, ShredError, Step
from .pipeline import shred, with_paths
from .udf import register_udf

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
