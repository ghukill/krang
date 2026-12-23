# Krang

## Installation

```sh
# uv tool
uv tool install git+https://github.com/ghukill/krang

# python library
uv add git+https://github.com/ghukill/krang

# include YAML and TOML support
uv add "krang[yaml,toml] @ git+https://github.com/ghukill/krang"
```

## Overview

Krang is a library to extract information from hetergeneous file formats and schemas into a normalized and cross-source queryable structure.

### Example: CLI and visual representation of nodes

In this example, we'll shred an XML, JSON, and CSV file that contain similar information.

Shred XML:
```shell
krang tests/fixtures/hello-world/hello-world.xml --tree
```

```text
0 document
  1 element items
    2 element item
      3 element goober
        4 attribute id = "abc123"
        5 attribute type = "foo"
        6 text = "42"
      7 element tronic
        8 attribute id = "def456"
        9 text = "horse"
    10 element item
      11 element goober
        12 attribute id = "ghi789"
        13 attribute type = "foo"
        14 text = "101"
      15 element tronic
        16 attribute id = "jkl012"
        17 text = "fish"
```

Shred JSON:
```shell
krang tests/fixtures/hello-world/hello-world.json --tree
```

```text
0 document
  1 object
    2 array "items"
      3 object [1]
        4 object "goober"
          5 string "id" = "abc123"
          6 string "type" = "foo"
          7 number "value" = 42
        8 object "tronic"
          9 string "id" = "def456"
          10 string "value" = "horse"
      11 object [2]
        12 object "goober"
          13 string "id" = "ghi789"
          14 string "type" = "foo"
          15 number "value" = 101
        16 object "tronic"
          17 string "id" = "jkl012"
          18 string "value" = "fish"
```

Shred CSV:
```shell
krang tests/fixtures/hello-world/hello-world.csv --tree
```

```
0 document
  1 array
    2 object [1]
      3 string "goober_id" = "abc123"
      4 string "goober_type" = "foo"
      5 string "goober" = "42"
      6 string "tronic_id" = "def456"
      7 string "tronic" = "horse"
    8 object [2]
      9 string "goober_id" = "ghi789"
      10 string "goober_type" = "foo"
      11 string "goober" = "101"
      12 string "tronic_id" = "jkl012"
      13 string "tronic" = "fish"
```

Note that attributes and text are preserved across all three formats, and the tree results are _similar_, but not _identical_.  This is what Krang gets you: agnostic handling of file formats and schemas, resulting in structured data that is _close_ enough for interpretation and analysis across data sources.

Each line in this `--tree` is a "node" in Krang's output. You can also export nodes as JSON Lines or Parquet, or keep them in DuckDB for later analysis.

## Shred once, interpret later

```sh
krang shred tests/fixtures/hello-world/hello-world.xml hello.duckdb
krang shred tests/fixtures/hello-world/hello-world.json -o hello.duckdb
krang shred tests/fixtures/hello-world/hello-world.csv hello.duckdb
```

To store nodes, `shred` takes a file (or `-` for stdin) and a DuckDB target, either as the last argument or with `--output`. It creates the database if needed and appends to `nodes`. Each document gets a fresh UUID, even when you read the same file twice. With `--documents`, each match gets its own UUID. Node and parent IDs are local to a document. **Always join on the document ID too.**

At this point the database holds just 51 nodes. You can close it, move the source files away, and ask where `42` occurs:

```sql
SELECT node_id, kind, name, value FROM nodes WHERE value = '42' ORDER BY node_id;
-- 5  string  goober  42
-- 6  text    NULL    42
-- 7  number  value   42
```

Now describe where those nodes occur:

```sh
krang pathways hello.duckdb
krang variants hello.duckdb
krang explore hello.duckdb
```

A **pathway** describes structure, including kinds, names and namespaces, not positions or values. A **variant** adds the XML/HTML attribute values along that pathway. Text and attribute nodes share their owner's definition. The outer document root has no association. For the three files above there are 21 pathways, 23 variants and 48 links to each kind of definition.

```sql
SELECT n.value, p.path, v.attributes
FROM nodes n
JOIN node_variants USING (document_id, node_id)
JOIN variants v USING (variant_id)
JOIN pathways p USING (pathway_id)
WHERE n.value = '42';
```

`pathways` and `variants` store distinct definitions. `node_pathways` and `node_variants` associate occurrences with them. The display `path` is a label, not an identifier; query `steps` for structure.

### JSON Lines input

```sh
krang shred part_000.jsonl -o works.duckdb
printf '{"id":1}\n{"id":2}\n' | krang shred - --from jsonl --to tree
```

Krang reads `.jsonl` and `.ndjson` files with DuckDB's `read_ndjson_objects()` rather than loading the entire file into one BLOB. Each nonblank line is a separate JSON document. Duplicate keys and exact number tokens are preserved. A malformed record aborts the append.

`krang shred` assigns each record a fresh UUID in the database. Other exports and Python's `krang.shred(Path("part_000.jsonl"))` use one-based record numbers for `document_id`. Node IDs restart at zero in each document.

Use `--from jsonl` (or `ndjson`) for stdin or other extensions, and `format="jsonl"` for Python strings, bytes or streams. Non-file inputs are copied to a temporary file for DuckDB. JSON Lines already sets the document boundaries, so don't combine it with `--documents` or `--sql`.

### Incremental enrichment

Append more documents with `krang shred`, then rerun `krang pathways` and `krang variants`. Each command checks **its own link table**, computes with complete documents, and adds only missing associations. Running either again with no new input is a no-op. Variants require pathway links for the pending documents. Neither command changes nodes.

Skip options apply **only to this invocation**. Omit them to include all attributes for pending documents. To apply different policies to two sources, finish enriching the first before appending the second. To try another interpretation of *all* documents without disturbing the first:

```sh
krang variants hello.duckdb --variants without_ids --variant-skip-attribute id
krang explore hello.duckdb --variants without_ids
```

This creates `without_ids` and `node_without_ids`. The two XML `goober` elements now share a variant, but their `id` attributes remain in `nodes`. Names are case-sensitive; use `--variant-skip-attribute id,class` or repeat the option.

- Use `--schema` (default `main`), `--nodes`, `--pathways` and `--variants` to select tables. Link names default to `node_` plus the definition table name; override with `--node-pathways` or `--node-variants`. Use simple SQL identifiers and pass matching names on each command.
- `--recreate` rebuilds the selected output, including its links, in one transaction. On `variants` this reapplies the current policy to **every** document. Replacing nodes with dependent enrichments or changing existing pathway links is refused. The CLI uses table comments to recognize its outputs; it will not overwrite unrelated tables.
- The original `krang INPUT -o NEW.duckdb` remains a one-shot export with `variant_id` on nodes. It is not an incremental target. `--tree`, `--pathways` (the outline), `--sql` and other one-shot exports still work.

### Export results without updating the database

```sh
krang shred tests/fixtures/hello-world/hello-world.xml --to tree
krang shred tests/fixtures/hello-world/hello-world.json -o nodes.jsonl
krang pathways hello.duckdb --to tree
krang pathways hello.duckdb --to csv > pathways.csv
krang variants hello.duckdb --variant-skip-attribute id -o variants.parquet
krang variants hello.duckdb --to jsonld -o variants.jsonld
```

**Without output options**, `pathways` and `variants` update missing associations in the input database. **With `--to` or `--output`**, they open it read-only and compute over **all** documents, even if every node already has links. Exporting pathways needs only nodes. Exporting variants needs the stored pathways and their links, but not a variants table. The current invocation's skip list applies to the entire export; it never changes or inherits previously stored interpretations. `--recreate` does not apply to exports.

Use `-t`/`--to` to select a format and `-o`/`--output` to write a file. Non-DuckDB formats default to stdout. `-o -` alone selects JSON Lines on stdout. A recognized file extension selects the format unless `--to` overrides it. For `shred`, the final positional target is always a DuckDB file; use `-o` for other files. `krang shred INPUT -o PATH` still defaults to DuckDB for unrecognized extensions.

| Format | Result |
|---|---|
| `jsonl` | One node or linked occurrence per line. Enrichments include the document and node IDs alongside the full definition. |
| `csv`, `tsv` | The same rows with a header. Nested steps, attributes and namespace maps are JSON; `\N` denotes SQL NULL. |
| `parquet` | A single typed table, including nested columns. |
| `tree` | Individual nodes for `shred`; an outline with document and occurrence counts for enrichments. Text and attribute links don't inflate owner counts. |
| `jsonld` or `json-ld` | One JSON-LD 1.1 document with a local context and `@graph`. |
| `duckdb` | `shred` writes to its incremental target. Enrichment exports require a **new** output file and write just the definition and link tables, not a copy of the source database. |

A trailing slash (`-o results/`) selects a Parquet folder. For enrichments this splits definitions and links into two files using the chosen table names. For document input it writes the one-shot `nodes`, `pathways` and `variants` files. A folder must be new or empty.

JSON-LD represents **structure**, not a crosswalk to a domain vocabulary. Standalone shreds use graph-local blank node IDs and `parent` links. Enrichment graphs use `urn:krang:node:<document_id>:<node_id>` so pathway and variant exports from the same database refer to the same occurrences. Each definition appears once; variants link to their pathways. Steps and attributes are ordered lists. Definition IDs and source number tokens are strings to avoid numeric rounding.

### Python and SQL

Python returns native DuckDB relations, one row per linked occurrence with its definition. The caller controls persistence. For example, on the database above:

```python
import duckdb
import krang

with duckdb.connect('hello.duckdb', read_only=True) as db:
    nodes = db.table('nodes')
    paths = krang.pathways(nodes).materialize()
    qualified = krang.variants(nodes, paths, variant_skip_attribute='id')
    print(qualified.project('variant_id').distinct().count('*').fetchall())  # [(21,)]
```

Use a table, query or Parquet relation containing **complete documents** on the same connection. Row order doesn't matter. An unkeyed Python relation is treated as a single document with `document_id = 1`. `krang.variants(nodes)` computes pathways if omitted; pass materialized pathways or `db.sql('FROM node_pathways JOIN pathways USING (pathway_id)')` to reuse them. `krang.shred(source)` still returns the original single-call snapshot.

`krang.register_udf(db)` and `krang shell` also provide SQL table macros. They read relations by name; supply a `document_id` column. On a registered connection to the example database:

```sql
FROM krang_pathways('nodes');
FROM krang_variants('nodes', 'pathways', 'node_pathways', variant_skip_attribute := ['id']);
```

Unlike the CLI, these functions compute over the supplied input and never write output tables or track coverage.
