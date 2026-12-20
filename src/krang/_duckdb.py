"""Optional DuckDB output: one complete shred in a new database."""

from collections.abc import Iterable
from itertools import islice
from os import PathLike
from pathlib import Path

from ._model import _COLUMNS, Node, ShredError
from ._output import staged_file, text_row

_CREATE = """
CREATE TABLE nodes (
    node_id BIGINT, parent_id BIGINT, relationship VARCHAR, position BIGINT,
    depth INTEGER, kind VARCHAR, name VARCHAR, value VARCHAR, number_token VARCHAR,
    namespace VARCHAR, prefix VARCHAR, namespace_declarations MAP(VARCHAR, VARCHAR)
)
"""
# Bind a list per column, not one query per node. Decode only the namespace
# map; even very large number tokens travel as ordinary strings.
_INSERT = "INSERT INTO nodes SELECT " + ", ".join(
    "unnest(?)::JSON::MAP(VARCHAR, VARCHAR)"
    if name == "namespace_declarations"
    else "unnest(?)"
    for name in _COLUMNS
)


def write_duckdb(nodes: Iterable[Node], destination: str | PathLike[str]) -> None:
    """Create a DuckDB file with a nodes table. Never replace an existing file."""
    try:
        import duckdb
    except ImportError as exc:
        raise ImportError("DuckDB output requires 'krang[duckdb]'") from exc

    with staged_file(Path(destination), replace=False) as staged:
        try:
            with duckdb.connect(str(staged)) as connection:
                connection.execute(_CREATE)
                rows = map(text_row, nodes)
                while batch := list(islice(rows, 10_000)):
                    try:
                        connection.execute(_INSERT, list(zip(*batch)))
                    except RuntimeError as exc:
                        # DuckDB 1.4 raises a pybind11 cast error for lone surrogates.
                        raise ShredError(
                            f"cannot bind DuckDB values (strings require UTF-8): {exc}"
                        ) from exc
        except (duckdb.Error, UnicodeEncodeError) as exc:
            raise ShredError(f"cannot write DuckDB: {exc}") from exc
