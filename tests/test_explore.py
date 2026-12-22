import io
import json
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import duckdb

from krang import register_udf
from krang._explore import Explorer, ExplorerServer
from krang.cli import main

SEARCH = {"source": "x", "attributes": [], "search": [], "sort": "docs", "offset": 0}
RECORD = """<r><f t="1"><s id="{0}a" c="k">it''s {0}</s> <s id="{0}b" c="k"><b>in</b></s></f>
<f t="2"><s id="{0}c" c="&lt;/script>">two</s></f></r>"""


def sample(path: Path) -> None:
    with duckdb.connect(str(path)) as db:
        register_udf(db)
        db.execute(
            f"""
            CREATE TEMP TABLE shreds AS
            SELECT source, document_id, krang_layers(document, 'auto') AS layers FROM (
                SELECT 'x' AS source, 'd' || lpad(i::VARCHAR, 2, '0') AS document_id,
                       format('{RECORD}', i) AS document FROM range(12) t(i)
                UNION ALL SELECT 'y', 'd01', '{{"n":[1,null]}}'
            );
            CREATE TABLE nodes AS SELECT source, document_id,
                unnest(layers.nodes, recursive := true) FROM shreds;
            -- repeated definitions, like independent loads into one table
            CREATE TABLE pathways AS
                SELECT unnest(layers.pathways, max_depth := 2) FROM shreds;
            CREATE TABLE variants AS
                SELECT unnest(layers.variants, max_depth := 2) FROM shreds;
            """
        )


class TestExplore(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.tmp / "sample.duckdb"
        sample(self.path)

    def test_grouping_values_and_generated_sql(self):
        with duckdb.connect(str(self.path), read_only=True) as db:
            explorer = Explorer(db, "sample")
            self.assertEqual(
                explorer.sources["x"],
                {"docs": 12, "attributes": [["c", 2], ["t", 2], ["id", 36]]},
            )
            for names, matches, subfields in (
                ([], 4, [(36, 36)]),
                (["c"], 5, [(24, 24), (12, 12)]),
                (["c", "t", "id"], 51, [(1, 1)] * 36),
            ):
                with self.subTest(names=names):
                    result = explorer.paths(SEARCH | {"attributes": names})
                    self.assertEqual(result["matches"], matches)
                    self.assertEqual(result["hits"], 84)
                    result = explorer.paths(
                        SEARCH
                        | {"attributes": names, "search": ["r/f/s"], "sort": "hits"}
                    )
                    rows = [r for r in result["rows"] if len(r["steps"]) == 3]
                    self.assertEqual(
                        [(r["variants"], r["hits"]) for r in rows], subfields[:18]
                    )
                    for row in result["rows"]:
                        # count the elements rather than their text
                        sql = row["sql"].rstrip(";").replace("= 'text'", "= 'element'")
                        self.assertEqual(len(db.execute(sql).fetchall()), row["hits"])

            result = explorer.paths(
                SEARCH | {"attributes": ["c", "t"], "search": ['T="1"', 'c="k"', "/s"]}
            )
            row = next(r for r in result["rows"] if len(r["steps"]) == 3)
            self.assertEqual((row["docs"], row["hits"], row["filled"]), (12, 24, 12))
            request = {
                "source": "x",
                "pathway_id": row["pathway_id"],
                "attributes": ["c", "t"],
                "kept": row["attributes"],
                "offset": 0,
            }
            values = explorer.values(request)
            self.assertEqual(len(values), 10)
            self.assertEqual(
                [(v[0], v[3], v[4]) for v in values[:2]],
                [
                    ("d00", "it's 0", [["id", "0a"], ["c", "k"]]),
                    ("d00", None, [["id", "0b"], ["c", "k"]]),
                ],
            )
            self.assertEqual(len(explorer.values(request | {"offset": 20})), 4)
            result = explorer.paths(SEARCH | {"source": None, "search": ["n/[]"]})
            self.assertEqual(
                [(r["source"], r["hits"], r["filled"]) for r in result["rows"]],
                [("y", 1, 1), ("y", 1, 0)],
            )

    def test_single_document_without_keys(self):
        path = self.tmp / "one.duckdb"
        source = self.tmp / "one.xml"
        source.write_text("<a><b>x</b></a>")
        self.assertEqual(main([str(source), "-o", str(path)]), 0)
        with duckdb.connect(str(path), read_only=True) as db:
            explorer = Explorer(db, "one")
            result = explorer.paths(SEARCH | {"source": "", "search": ["b"]})
            (row,) = result["rows"]
            self.assertEqual(db.execute(row["sql"].rstrip(";")).fetchall(), [(3, "x")])

    def test_local_routes(self):
        with (
            duckdb.connect(str(self.path), read_only=True) as db,
            ExplorerServer(Explorer(db, "</script><title>")) as server,
        ):
            self.assertEqual(server.server_address[0], "127.0.0.1")
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()

            def request(route, body=None, **headers):
                with closing(
                    HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                ) as client:
                    if body is None:
                        client.request("GET", route, headers=headers)
                    else:
                        headers["Content-Type"] = "application/json"
                        client.request("POST", route, json.dumps(body), headers)
                    resp = client.getresponse()
                    return resp.status, resp.read()

            try:
                status, html = request(server.route)
                self.assertEqual(status, 200)
                self.assertNotIn(b"</script><title>", html)
                self.assertIn(rb"\u003c/script>\u003ctitle>", html)
                self.assertEqual(request("/")[0], 404)
                self.assertEqual(request(server.route, Host="other.example")[0], 404)
                paths = server.route + "paths"
                self.assertEqual(
                    request(paths, SEARCH, Origin="https://other.example")[0], 404
                )
                status, body = request(paths, SEARCH)
                self.assertEqual(status, 200)
                row = json.loads(body)["rows"][0]
                for bad in (
                    [],
                    {},
                    SEARCH | {"source": "missing"},
                    SEARCH | {"sort": "docs; DROP TABLE nodes"},
                    SEARCH | {"offset": -1},
                    SEARCH | {"attributes": "id"},
                ):
                    self.assertEqual(request(paths, bad)[0], 400, bad)
                values = {
                    "source": "x",
                    "pathway_id": row["pathway_id"],
                    "attributes": [],
                    "kept": [],
                    "offset": 0,
                }
                status, body = request(server.route + "values", values)
                self.assertEqual((status, len(json.loads(body))), (200, 10))
                for bad in ({"pathway_id": "1 OR 1"}, {"kept": [{}]}, {"offset": "0"}):
                    status, _ = request(server.route + "values", values | bad)
                    self.assertEqual(status, 400, bad)
            finally:
                server.shutdown()
                worker.join(timeout=5)

    def test_launcher_and_invalid_inputs(self):
        with (
            redirect_stderr(io.StringIO()) as err,
            patch("krang._explore.webbrowser.open") as launch,
            patch.object(
                ExplorerServer, "serve_forever", side_effect=KeyboardInterrupt
            ),
        ):
            missing = self.tmp / "missing.duckdb"
            self.assertEqual(main(["explore", str(missing)]), 1)
            self.assertFalse(missing.exists())
            with duckdb.connect(str(missing)) as db:
                db.execute("CREATE TABLE nodes(node_id BIGINT)")
            self.assertEqual(main(["explore", str(missing)]), 1)
            self.assertIn("expected nodes, pathways and variants", err.getvalue())
            before = self.path.read_bytes()
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["explore", str(self.path), "--no-browser"]), 0)
            launch.assert_not_called()
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["explore", str(self.path)]), 0)
            launch.assert_called_once_with(out.getvalue().strip())
            self.assertEqual(self.path.read_bytes(), before)
