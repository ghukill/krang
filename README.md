# Krang

```text
               .-~~~~-._.-~~~~-.
           .--'  .--.  |  .--.  '--.
         .'   .-'    ) | (    '-.   '.
        (   .'  .---'  |  '--.   )    )
       .-' (   (    .-' '-.   '-'  ) '-.
      (   .-'   '--'       '---.  (     )
       ) (     .-.           .-. `-'   (
      (   '--.( o )         ( o ).--'   )
       )  .    '-'    \_/    '-'    .  (
     .'  ( `-.._               _..-' )  '.
    (  .-' (____'~~~~\   /~~~~'____) '-.  )
     \ `-._ `=========\_/========='   _.' /
      `--. )          | |           ( .-'
         `'        ___|_|___         `'
                 .'    |    '.
               (o)    (o)    (o)
```

Turn hierarchical documents into ordered, typed node rows in DuckDB.
Each occurrence gets a parent pointer, so you can ask new questions without
parsing a flattened key or reopening the document. A string containing another
document? [Shred it in place](#embedded-documents) without losing the original.

Use the CLI, [register a Python UDF](#duckdb), or start `uv run krang shell`
and try `FROM krang_rows('<title>Cats</title>', 'xml');`. The [Python
iterator](#python) still works independently of SQL.

## Try it

From this checkout with [uv](https://docs.astral.sh/uv/):

```sh
printf '%s\n' '<foo><bar animal="true">42</bar></foo>' | uv run krang --to tree
```

```text
0 document
  1 element foo
    2 element bar
      3 attribute animal = "true"
      4 text = "42"
```

```sh
printf '%s\n' '{"foo":{"bar":{"animal":true,"value":42}}}' | uv run krang --to tree
```

```text
0 document
  1 object
    2 object "foo"
      3 object "bar"
        4 boolean "animal" = true
        5 number "value" = 42
```

Same navigation, different facts. The XML attribute is a string. The JSON
member is a boolean. Krang doesn't decide that they mean the same thing.

## Command line

By default, `krang` reads stdin and writes **JSON Lines** to stdout: one
complete node per line, including the document node. Use a path to read or
write a file and `--from` / `--to` to specify formats independently.

```sh
uv run krang examples/animals.xml --to tree
uv run krang examples/animals.json | jq 'select(.name == "value") | {parent_id, kind, value}'
uv run krang examples/record.xml -o record.csv
uv run krang -i examples/animals.json -f json -t tsv -o -
uv run krang examples/record.xml -o record.parquet
uv run krang examples/record.xml -o record.duckdb
```

| | Input | Output |
|---|---|---|
| Path | `INPUT` or `-i, --input PATH` | `-o, --output PATH` |
| Format | `-f, --from FORMAT` | `-t, --to FORMAT` |
| Omitted path or `-` | stdin | stdout (except DuckDB) |
| Formats | `xml`, `json`, `csv`, `tsv`, `html`, `yaml`, `toml`, `auto` | `jsonl`, `csv`, `tsv`, `parquet`, `duckdb`, `tree` |

Explicit formats win. Otherwise the CLI uses the final file extension,
case-insensitively (`.htm` and `.yml` also work). Without a recognized
extension, input detection distinguishes XML from JSON and output defaults to
JSON Lines. `--from auto` forces content detection regardless of extension.

`--format`, `--tree` and `--parquet PATH` still work as aliases for `--from`,
`--to tree` and `--to parquet -o PATH`. A bare `-t` still means tree unless
followed by an output format name.

File outputs are staged beside the destination and published only on success.
They replace existing files **except DuckDB**, which requires a new path.
Don't use the input or rules file as the output. Check the exit status when
piping stdout; it can be partial on failure.

With the DuckDB CLI on macOS or Linux, derive a MARC title entirely from the
shred. [The query](examples/title.sql) finds `245` fields, joins subfields `a`
and `b` to their own parent, then concatenates their text in document order.

```sh
uv run krang examples/record.xml | duckdb -list -f examples/title.sql
# node_id|title
# 7|Cats : a history /
```

## Install

Krang requires Python 3.11+. DuckDB 2.x, the UDF, XML, JSON, HTML, CSV, TSV
and CLI Parquet output are included. The DuckDB executable and `jq` are
separate, optional tools. Only YAML, TOML and the Python PyArrow writer need
extras.

From a neighboring Python project, `uv add ../krang` installs both the library
and `uv run krang`. For a standalone command, run `uv tool install .` in this
checkout. `python -m krang` works in an environment with Krang installed.

## Choosing documents

By default, one input is one document. Use `--documents` for multiple matches:

```sh
uv run krang examples/animals.xml --documents '/foo/bar' -o bars.duckdb
uv run krang examples/animals.json --documents '$.foo.bar[*]' -o bars.parquet
printf '<main><p>One<p>Two' | uv run krang -f html --documents '//main/p' -t tree
```

Each match gets a one-based `document_id` and its own `0 document` node.
The wrapper and unmatched siblings are omitted. Node IDs, paths and embedded
rules start over at each match. Zero matches and invalid selectors are errors.

- **XML and HTML:** XPath 1.0 element queries. For XML, use prefixes from
  the root or supply `--namespace PREFIX=URI` (repeatable). For example:
  `--namespace o=http://www.openarchives.org/OAI/2.0/ --documents '/o:OAI-PMH/o:ListRecords/o:record'`.
  Unprefixed XML names match no namespace. For HTML use unprefixed names
  against the recovered HTML5 tree. Selected elements retain namespaces,
  inherited declarations and mixed content, without a new wrapper.
- **JSON:** JSONPath, e.g. `$[*]` or `$.items[?@.active == true]`. A match
  can be any value. Named steps and wildcards retain duplicate occurrences.
  Filter comparisons use native numbers and last-key lookup; emitted nodes
  retain the original number tokens and duplicate keys.

### Already one document per row?

Use **either** `--documents` **or** `--sql`. The latter takes one trusted DuckDB
SELECT returning a column named `document` and optionally `document_id`.
Only these columns are consumed. A positional database file is attached
read-only as `src`. Use `-f` for the document type, not the container type.
Without it each value is auto-detected as XML or JSON.

```sh
uv run krang --sql "SELECT id AS document_id, metadata AS document FROM 'records.parquet'" -f xml -o nodes.parquet
uv run krang catalog.duckdb --sql 'SELECT id AS document_id, xml AS document FROM src.records' -o nodes.duckdb
uv run krang --sql "SELECT json AS document FROM read_json_objects('items.json', format='array')" -t tree
```

If the source lacks a key, Krang assigns `row_number() OVER ()` for that run.
Use a unique, non-null source key for repeatable joins. **Match both document ID
and node ID** when joining nodes. SQL NULL documents produce no rows. Only run
trusted SQL; DuckDB can access files and other resources.

## Input formats

The Python API detects XML and JSON from content, never file extensions.
For other inputs use `format=` in Python or a recognized extension or `-f` on
the CLI. CSV, TSV, HTML, YAML and TOML inputs are read in full; byte input for
these formats must be UTF-8 (an initial BOM is accepted).

| Format | Install | Node representation |
|---|---|---|
| `xml` | Base | Elements, attributes and mixed content, including namespaces. |
| `json` | Base | Objects, arrays and typed values, including duplicate keys. |
| `csv`, `tsv` | Base | An array of rows, each an array of strings. Python's strict CSV reader, comma or tab delimiter respectively. No header inference, padding, trimming or type conversion. |
| `html` | Base | html5lib's HTML5 tree, including implied elements, comments, SVG namespaces and a `doctype` node with optional `publicId` and `systemId` attributes. No scripts run or resources fetched. |
| `yaml` | `krang[yaml]` | PyYAML events for one document. `mapping` holds ordered `pair` items with separate `key` and `value` children. Sequences are arrays. `scalar` values are strings; explicit tags, anchors and scalar styles are attributes. `alias` stores the anchor name. No type inference, alias expansion, merges or object construction. |
| `toml` | `krang[toml]` | TOMLKit tables and arrays in source order, strings and booleans, plus `toml-integer`, `toml-float`, `toml-date`, `toml-time` and `toml-datetime` with literal text values. Dotted keys can produce repeated table occurrences rather than a merged dictionary. |

These are parser results, not a source round trip. HTML recovers from markup
errors and can insert or move elements. YAML and TOML comments aren't nodes.

```sh
printf 'id,id\n007,\n' | uv run krang -f csv -t tree
printf 'id\tname\n007\tCats\n' | uv run krang -f tsv -t tree
printf '<p>before<br>after' | uv run krang -f html -t tree
printf 'x: &a [yes, *a]\n' | uv run --extra yaml krang -f yaml -t tree
printf 'size = 1_000\n' | uv run --extra toml krang -f toml -t tree
```

## Python

```python
from pathlib import Path
from krang import shred

nodes = list(shred(Path("examples/animals.xml")))
bar_ids = {
    n.parent_id for n in nodes
    if n.kind == "attribute" and n.name == "animal" and n.value == "true"
    and nodes[n.parent_id].name == "bar"
}
print([n.value for n in nodes if n.kind == "text" and n.parent_id in bar_ids])
# ['42'] — not the 99 in the next bar, or the 42 in the note
```

`shred(source, *, format=None, embedded=(), on_skip=None)` accepts literal `str`
or `bytes`, a `Path`, or an open binary or text stream. Caller-owned streams
stay open. Omit the CLI filename or use `-` for stdin.

`shred` yields `Node` objects in preorder. You only need `list()` for random
access. IDs are contiguous within a document, so a complete list can be
indexed by `node_id`. Supply your own document ID when combining shreds.

| Field | Meaning |
|---|---|
| `node_id`, `parent_id`, `depth` | Outer document is ID 0 at depth 0, with no parent. |
| `relationship` | `child`, `attribute`, `member`, `item`, `key`, `value`, `embedded`, or `None` for the outer document. |
| `position` | One-based within the parent and relationship. No position for attributes or the outer document. |
| `kind` | `document`; `element`, `attribute`, `text`, `comment`, `processing-instruction`; `object`, `array`, `string`, `number`, `boolean`, `null`; see [input formats](#input-formats) for additional kinds. |
| `name` | Element or attribute name, doctype, instruction target, or literal member key. Array items are unnamed. |
| `value` | String, boolean, integer, `Decimal`, or `None`. Check `kind` for JSON null versus a container. |
| `number_token` | Original JSON number spelling, e.g. `-0` or `1.2300e+400`. |
| `namespace`, `prefix` | XML namespace URI and source prefix, when present. |
| `namespace_declarations` | Local bindings on this element only. Empty prefix means default namespace; empty URI unsets it. |

`node.to_dict()` gives a shallow Python row. `node.to_json()` returns the same
JSON object text the CLI emits. It writes numbers as numbers, with a second,
textual `number_token` in case a downstream tool rounds them.

### Paths without string parsing

`with_paths` pairs each node with a hashable tuple of `Step` objects. A step
contains relationship, kind, name, and namespace, not sibling position or
value. Pass the full ordered iterator; filter **after** computing paths.

```python
from collections import Counter
from krang import shred, with_paths

counts = Counter(
    path for node, path in with_paths(shred('{"x":[42,42,"42"]}'))
    if node.relationship == "item"
)
for path, count in counts.items():
    print(path[-2].name, path[-1].kind, count)
# x number 2
# x string 1
```

## Embedded documents

Pass a `Rule` to interpret a specific structural path during the initial shred.
The outer value stays intact. The inner `document` becomes its child with
relationship `embedded`, position 1. Both use the same contiguous preorder IDs;
changing the rules can change subsequent IDs.

```python
from pathlib import Path
from krang import Rule, Step, shred

page = Rule(
    path=(Step("child", "object", None, None),
          Step("member", "string", "html_base64", None)),
    handlers=("base64",),
    format="html",
)
nodes = list(shred(Path("examples/embedded.json"), embedded=[page]))
assert nodes[2].name == "html_base64"
assert nodes[3].kind == "document" and nodes[3].parent_id == 2
```

Paths are exact tuples from `with_paths`, starting below a document, with no
wildcards or position tests. Each matching `string`, `text`, `attribute` or
YAML `scalar` is eligible. Use one rule per path. `nested=(another_rule,)`
matches relative to the new document, not the outer root. Only explicitly
configured levels are expanded.

Handlers run left to right on the value's UTF-8 bytes. `"base64"` is strict
standard Base64. `"url"` decodes percent escapes, preserves `+` and never makes
a request. `("zip", "page.html")` and `("tar", "page.html")` select a single
regular member by exact name, in memory. For example, `handlers=("base64",
("zip", "page.html"))` decodes an archive and reads one page. ZIP supports
stored and deflated members; TAR must be uncompressed. Archive inputs, selected
members and final decoded documents are limited to 2 MiB each. No extraction to
disk, encrypted entries or links. These limits aren't a memory sandbox.

The CLI takes a JSON array of the same rules, using arrays for tuples and
`[relationship, kind, name, namespace]` for steps. This [example](examples/embedded-rules.json)
also shreds JSON inside a `script` in the HTML head:

```sh
uv run krang examples/embedded.json --embedded examples/embedded-rules.json --to tree
```

Each embedded parse is buffered until complete. Empty payloads, decoding
failures and invalid embedded documents leave the original value with **no
partial subtree**. Supply `on_skip=lambda node_id, reason: ...` for diagnostics;
the CLI reports skips on stderr. Configuration errors, missing extras and
outer-document errors are **not** skipped.

## CSV and TSV output

`krang data.csv -o nodes.tsv` shreds the input rows and cells into **nodes**;
it doesn't just change the delimiter. Both writers emit a header with the
`Node` fields, then one row per node in preorder. Fields use CSV quoting
(including doubled quotes), with comma or tab separators and CRLF row endings.

- As in Parquet, `value` uses the exact number token, lowercase `true`/`false`,
  or the original text. Namespace declarations are JSON objects in one cell.
- A missing field is `\N`; an empty string stays empty. A string starting with
  a backslash gets one extra leading backslash. After CSV parsing, decode an
  exact `\N` as null, then remove one backslash from any doubled leading pair.

`write_csv(nodes, destination)` and `write_tsv(nodes, destination)` accept paths
or open text streams (use `newline=""`). Caller-owned streams stay open.

## DuckDB

**New in 0.2.0:** DuckDB now handles input, compute, and output. It reads
source documents, runs the Krang UDF to shred them into nodes, and writes
the rows directly to tables or files.

### Shred a column with SQL (experimental)

Register once on the DuckDB instance that will run the query:

```python
import duckdb
from krang import register_udf

with duckdb.connect() as db:
    register_udf(db)
    db.sql("""
        SELECT record_id, unnest(krang(payload, fmt), recursive := true)
        FROM (VALUES
            (1, '<title>Cats</title>', 'xml'),
            (2, '{"title":"Dogs"}', 'json')
        ) AS docs(record_id, payload, fmt)
    """).show()
```

`krang(document, format)` accepts text or bytes and returns one ordered list of
node structs per input row, with the same fields and types as the DuckDB writer.
Use `'auto'` for XML/JSON detection. SQL NULL inputs return SQL NULL; a JSON
`null` document produces a document node and a null node. A parse error fails
the query. To configure selection in Python pass `documents=` and optionally
`namespaces=` to `register_udf`. Match IDs are local to the input row, so keep
the source key too. `embedded=` and `on_skip=` work as for `shred`.

### Insert nodes from a table

Call `register_udf(db)` on the connection that has your source and destination
attached. For example, given `lake.records(source, record_id, payload, fmt)`
and a destination with the two source keys and the node columns:

```sql
INSERT INTO lake.nodes BY NAME
SELECT d.source, d.record_id, n.*
FROM lake.records AS d
CROSS JOIN LATERAL krang_rows(d.payload, d.fmt) AS n;
```

To create and populate the destination on the first run, replace the
`INSERT INTO` line with `CREATE TABLE lake.nodes AS`. The macro expands the
list for each source row. Keep the source key alongside `node_id`; the
shredder doesn't assign cross-record IDs or deduplicate repeated inserts.
A SQL NULL payload contributes no nodes. Filter to the intended batch before
inserting, and use the consumer's transaction and retry policy.

### Interactive SQL

Registration isn't saved in a database file. Run `uv run krang shell` with a
matching DuckDB 2.x executable on your PATH and Quack available. This starts
an authenticated, temporary localhost server in Python and connects the real
DuckDB CLI to it. Exit with `.quit`. No native Krang extension is required.

```sql
-- One list, one struct per row, or one typed column per field:
SELECT krang('{"a":42}', 'json');
SELECT unnest(krang('{"a":42}', 'json'));
FROM krang_rows('{"a":42}', 'json');

-- The table macro is shorthand for recursive unnest. For many documents
-- use SELECT to carry any source columns through the expansion:
SELECT record_id, unnest(krang(metadata, 'xml'), recursive := true)
FROM 'records.parquet';
```

DuckDB readers can also supply preselected fragments. For example, with the
optional Webbed community extension installed:

```sql
LOAD webbed;
WITH records AS (
    SELECT unnest(xml_extract_elements(
        xml, '/o:OAI-PMH/o:ListRecords/o:record',
        MAP {'o': 'http://www.openarchives.org/OAI/2.0/'}
    )) AS payload
    FROM read_xml_objects('oai.xml')
)
SELECT row_number() OVER () AS document_id,
       unnest(krang(payload, 'xml'), recursive := true)
FROM records;
```

### Write a database file

The writer creates a **new** database with one `nodes` table, using the same
columns and value representation as [Parquet](#parquet), including a map for
namespace declarations. Order by `node_id` within each document.
No stdout, append or overwrite.

```sh
uv run krang examples/animals.xml -o animals.duckdb
duckdb -readonly animals.duckdb -c "SELECT node_id, parent_id, value FROM nodes WHERE name = 'animal' ORDER BY node_id"
```

```python
from pathlib import Path
from krang import shred, write_duckdb

write_duckdb(shred(Path("examples/record.xml")), "nodes.duckdb")
```

## Parquet

The CLI uses DuckDB COPY. Use `--to parquet` without an output path for binary stdout.

```sh
uv run krang examples/record.xml -o record.parquet
printf '%s\n' '["42",42,false,null]' | uv run krang --to parquet > values.parquet
duckdb -list -c "SELECT node_id, kind, value FROM 'values.parquet' WHERE depth = 2"
```

The separate Python iterator writer requires `krang[parquet]` (PyArrow):

```python
from pathlib import Path
from krang import shred, write_parquet

write_parquet(shred(Path("examples/record.xml")), "record.parquet")
```

`write_parquet(nodes, destination, *, row_group_size=100_000)` consumes the
iterator in batches. Pass one complete shred per file; IDs are document-local.
It writes Zstandard (level 3), Parquet 2.6 logical types and **2.0 data pages**.
The file has one row per node in preorder and the same columns as `Node`:

- `value` is UTF-8 text or SQL NULL. Read it with `kind`: strings are unchanged,
  booleans use `true`/`false`, numbers use their exact `number_token`, and JSON
  null has `kind = 'null'`. A lone surrogate cannot be encoded and raises
  `ShredError` rather than silently changing text.
- `namespace_declarations` is a map of strings to strings, not JSON text.

Output is staged on disk so a late parse error cannot publish a readable partial
shred. Local files are atomically replaced on success. For an open binary stream
(including stdout), copying starts after the file is complete; the caller owns
and closes the stream.

## Boundaries of this version

- The CLI scans files with DuckDB `read_blob` and binds stdin as a BLOB.
  The Python UDF builds a complete list **per input value**, including all
  matches for `--documents`. XPath uses an in-memory projection of the
  parsed tree; JSONPath runs on the decoded JSON, not DuckDB's normalized
  JSON values. For large collections prefer row-oriented `--sql` inputs.
  This is not bounded-memory streaming of one huge file.
- DuckDB expands the lists and writes database tables or uses COPY for
  Parquet, CSV and TSV. JSON Lines and tree output render fetched batches
  in Python to preserve number tokens, booleans and escaped surrogates.
- In the direct Python iterator, XML is read incrementally with Expat. Text, including indentation and tails,
  is coalesced between markup boundaries, not stripped. Memory includes the
  open ancestry, a batch of nodes, and the current text run. DTDs are rejected;
  external entities are never fetched.
- JSON is decoded **one whole document at a time** with Python's JSON decoder,
  then walked iteratively. Duplicate keys, order, and empty containers survive.
  Decoder nesting limits and Python's `Decimal` exponent range apply. A root
  array is one document unless selected. Use DuckDB readers via `--sql` for JSON Lines input.
- Consume the iterator to exhaustion to validate the whole document. Invalid or
  unsupported documents raise `krang.ShredError`; file errors raise `OSError`.
  The CLI reports errors on stderr and exits nonzero. Discard partial output on
  failure; use `set -o pipefail` in shell pipelines.

Run `uv run --all-extras python -m unittest` for the full suite, or
`uv run python -m unittest` for the base install. `uv build` builds
the distribution.
