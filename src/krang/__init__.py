"""Shred a structured document into addressable occurrences."""

from ._csv import write_csv, write_tsv
from ._duckdb import write_duckdb
from ._embedded import Rule
from ._model import Format, Node, ShredError, Step, with_paths
from ._parquet import write_parquet
from ._shred import shred

__all__ = [
    "Format",
    "Node",
    "Rule",
    "ShredError",
    "Step",
    "shred",
    "with_paths",
    "write_csv",
    "write_duckdb",
    "write_parquet",
    "write_tsv",
]
