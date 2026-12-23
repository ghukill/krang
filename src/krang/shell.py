"""Run the DuckDB 2.x CLI against an in-memory Python instance with krang()."""

import secrets
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from .enrichment import MACROS
from .udf import macros, register_udf


def shell(argv: list[str]) -> int:
    # Only consume leading Krang flags; leave DuckDB's arguments untouched.
    flags = set()
    while argv and argv[0] in ("--no-header", "--preserve-whitespace"):
        flags.add(argv[0])
        argv = argv[1:]
    with duckdb.connect() as db, TemporaryDirectory() as tmp:
        register_udf(
            db,
            header="--no-header" not in flags,
            preserve_whitespace="--preserve-whitespace" in flags,
        )
        # The remote CLI has its own session. Publish the macros in the
        # shared in-memory catalog as well as the registering session.
        for macro in (*macros(), *MACROS):
            db.execute("CREATE MACRO main." + macro)
        db.execute("LOAD quack")
        # Only listen on loopback. The server lives for the duration of the CLI.
        token = secrets.token_hex(32)
        [(uri, _, _)] = db.execute(
            f"CALL quack_serve('quack:127.0.0.1:0', token = '{token}')"
        ).fetchall()
        # Keep the temporary credential out of argv and interactive history.
        init = Path(tmp) / "connect.sql"
        init.write_text(
            f".bail on\nATTACH '{uri}' AS krang_db (TOKEN '{token}');\n"
            "CONNECT krang_db;\n.bail off\n",
            encoding="utf-8",
        )
        return subprocess.call(["duckdb", "-init", str(init), *argv])
