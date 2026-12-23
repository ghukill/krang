"""Shred a structured document into addressable occurrences."""

from .embedded import Rule
from .enrichment import pathways, variants
from .model import Format, Node, ShredError, Step
from .pipeline import shred, with_paths
from .udf import register_udf

__all__ = [
    "Format",
    "Node",
    "Rule",
    "ShredError",
    "Step",
    "pathways",
    "register_udf",
    "shred",
    "variants",
    "with_paths",
]
