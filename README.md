# Krang

Turn hierarchical documents into ordered, typed node rows in DuckDB.
Each occurrence gets a parent pointer, so you can ask new questions without
parsing a flattened key or reopening the document. A string containing another
document? [Shred it in place](#embedded-documents) without losing the original.

Use the [command line](#command-line), get a [DuckDB relation in Python](#python),
or [run SQL on your own connection](#sql). All three use the same shredding engine.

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

## Install

Krang requires Python 3.11+. DuckDB 2.x, the UDF, XML, JSON, HTML, CSV, TSV
and Parquet output are included. The DuckDB executable and `jq` are separate,
optional tools. Only YAML and TOML need extras.

From a neighboring Python project, `uv add ../krang` installs both the library
and `uv run krang`. For a standalone command, run `uv tool install .` in this
checkout. `python -m krang` works in an environment with Krang installed.

## Using Krang

| Interface | Who manages DuckDB? | Best for |
|---|---|---|
| [Command line](#command-line) | Krang | Shell pipelines and file conversion |
| [Python](#python) | Krang | Exploring and exporting a relation in a script or notebook |
| [SQL](#sql) | You, via `register_udf(db)` | Joining existing tables and processing records in bulk |

### Command line

By default, `krang` reads stdin and writes **JSON Lines** to stdout: one
complete node per line, including the document node. Use a path to read or
write a file and `--from` / `--to` to specify formats independently.

```sh
uv run krang examples/animals.xml --to tree
uv run krang examples/animals.xml --pathways
uv run krang examples/animals.json | jq 'select(.name == "value") | {parent_id, kind, value}'
uv run krang examples/record.xml -o record.csv
uv run krang -i examples/animals.json -f json -t tsv -o -
uv run krang examples/record.xml -o record.parquet
uv run krang examples/record.xml -o record.duckdb
uv run krang examples/record.xml -o record/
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
`--to tree` and `--to parquet -o PATH`. [`--pathways`](#too-many-variants) shows
the kinds of nodes in the input instead of the nodes themselves. A bare `-t` still means tree unless
followed by an output format name.

File outputs are staged beside the destination and published only on success.
They replace existing files **except DuckDB and Parquet folders**, which require
a new path. A folder ends with a slash.
Don't use the input or rules file as the output. Check the exit status when
piping stdout; it can be partial on failure.

### Explore a database

Browse what's in a DuckDB output, one [pathway](#pathways-and-variants) at a time:

```sh
uv run krang examples/record.xml -o record.duckdb
uv run krang explore record.duckdb
```

Switch attributes on to split a path by their values, or off to group it back
together. Attributes with few distinct values come first. Select a path to page
through its values and copy the SQL behind them. If the `nodes` table has a
`source` column, you can browse one source at a time.

This is a local viewer (experimental). It opens the file read-only and prints a
private URL on 127.0.0.1. Nothing is uploaded. Only open databases you trust.
**Ctrl-C** stops it. Use `--no-browser` to open the URL yourself or `--port 8765`
to choose a port.

### Python

`shred()` returns a **DuckDB relation**. Filter it, join it, or write it
directly with DuckDB. You don't need to set up a connection.

```python
from pathlib import Path
from krang import shred

nodes = shred(Path("examples/animals.xml"))
attributes = nodes.filter("kind = 'attribute'")
print(attributes.project("name, value").order("value").fetchall())
attributes.write_parquet("attributes.parquet", compression="zstd")
```

Use a `Path` for a file. Strings and bytes are literal documents, not filenames.
Open binary and text streams are read in full and left open. Each call runs
the UDF once over the input and stores the results in a private in-memory
DuckDB table. The relation keeps that database alive. Querying it again
doesn't reread the source or repeat embedding callbacks. The same database holds
the [pathways and variants](#pathways-and-variants) tables, which `query` can join:

```python
from krang import shred

nodes = shred('<a><b type="food">Foo</b></a>')
print(nodes.query("nodes", """
    SELECT path, value FROM nodes
    JOIN variants USING (variant_id) JOIN pathways USING (pathway_id)
    WHERE kind = 'text'
""").fetchall())
# [('a/b', 'Foo')]
```

Select matches with `documents=` (and optionally `namespaces=`), or supply
one trusted `sql=` query instead. The same [document boundaries](#choosing-documents)
apply as on the CLI. With `sql=`, omit the source or pass a database `Path`
to attach read-only as `src`.

```python
from krang import shred

nodes = shred('{"items":[{"x":-0},{"x":2.000}]}', documents="$.items[*]")
print(nodes.filter("name = 'x'").order("document_id").project("document_id, value").fetchall())
# [(1, '-0'), (2, '2.000')]

nodes = shred(sql="SELECT 42 AS document_id, '<title>Cats</title>' AS document")
```

For many records or an existing database, [register the UDF](#sql)
and write directly to your target instead of creating an intermediate table.

**Migrating from the iterator API:** use `nodes.order("node_id").to_dicts()`
for a single document's rows, or `iter_rows()` for tuples. The standalone
`write_csv`, `write_tsv`, `write_parquet` and `write_duckdb` helpers are gone.
Use DuckDB relation methods, SQL, or the CLI. DuckDB's native writers use their
own formatting and overwrite options, not the CLI's staged-file policy.

### SQL

If you already have a DuckDB connection, register Krang on it once. This
lets you read from and write to tables in the same query. To experiment
without setting up a connection, try the [interactive shell](#interactive-sql).

#### Shred a column with SQL (experimental)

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
node structs per input row, with the same [node columns](#node-columns) as `shred()`.
Use `'auto'` for XML/JSON detection. SQL NULL inputs return SQL NULL; a JSON
`null` document produces a document node and a null node. A parse error fails
the query. `krang_rows(document, format)` expands the list into rows.

#### Select documents in SQL

Both `krang()` and `krang_rows()` accept `documents :=` for the same
[XPath or JSONPath selection](#choosing-documents) as `--documents`.
For example, split an OAI-PMH response into records directly in `krang shell`:

```sql
create temp table nodes as
select n.*
from read_blob('oai.xml') as d,
     krang_rows(
         d.content, 'xml',
         documents := '/o:OAI-PMH/o:ListRecords/o:record',
         namespaces := map {'o': 'http://www.openarchives.org/OAI/2.0/'}
     ) as n;
```

No XML extension is needed. Each match starts at `node_id = 0` and gets a
one-based `document_id` **within the input row**. For multiple files or rows,
keep the source key alongside `document_id` and `node_id`.

```sql
select document_id, value
from krang_rows('[1,-0,2.000]', 'json', documents := '$[*]')
where kind = 'number'
order by document_id;

-- The scalar form returns a single list containing all matches.
select krang('<main><p>One<p>Two', 'html', documents := '//main/p');
```

Two-argument calls use the defaults from `register_udf(db)` (one document,
no `document_id` column unless configured with `documents=`). A SQL selector
replaces the registered selector for that call. The optional `namespaces :=`
map requires a selector and overrides individual registered prefix bindings.
`embedded=` and `on_skip=` still apply to each match.

#### Insert nodes from a table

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

#### Load nodes, pathways and variants

`krang_layers(document, format)` returns all three layers of
[pathways and variants](#pathways-and-variants) from one parse. Stage them, then
insert each list into its own table:

```sql
CREATE TEMP TABLE shreds AS
SELECT source, record_id, krang_layers(payload, fmt) AS layers FROM lake.records;

INSERT INTO lake.nodes BY NAME
SELECT source, record_id, unnest(layers.nodes, recursive := true) FROM shreds;

INSERT INTO lake.pathways BY NAME
SELECT DISTINCT ON (pathway_id) *
FROM (SELECT unnest(layers.pathways, max_depth := 2) FROM shreds)
WHERE pathway_id NOT IN (SELECT pathway_id FROM lake.pathways);

INSERT INTO lake.variants BY NAME
SELECT DISTINCT ON (variant_id) *
FROM (SELECT unnest(layers.variants, max_depth := 2) FROM shreds)
WHERE variant_id NOT IN (SELECT variant_id FROM lake.variants);
```

To create the tables on the first run, use `CREATE TABLE ... AS` and leave out the
`WHERE`. Loads don't need to coordinate, because the IDs are hashes of what they
describe. But two loads running at once can each add the same new definition, and
DuckLake won't reject it. A plain join would then count values twice, so read
through views:

```sql
CREATE VIEW lake.distinct_variants AS SELECT DISTINCT * FROM lake.variants;
CREATE VIEW lake.distinct_pathways AS SELECT DISTINCT * FROM lake.pathways;
```

Skips apply to a whole session. Shred each kind of source with its own connection:
`register_udf(db, variant_skip_attribute=["id", "parent"])`. `krang_layers` also
follows the registered `documents=` selector, but takes none per call.

#### Interactive SQL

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

You can also [select documents in SQL](#select-documents-in-sql) without
restarting the shell or changing the UDF registration.

## How it works

**New in 0.2.0:** DuckDB handles input, compute, and output. It passes each
document to Krang's Python user-defined function (UDF), which returns an
ordered list of nodes. DuckDB expands that list into [rows](#node-columns)
you can query or [export](#output-formats).

Each non-root node points to its parent by ID. That lets you tell which repeated
values belong together without guessing from their names or positions.

With the DuckDB CLI on macOS or Linux, derive a MARC title entirely from the
shred. [The query](examples/title.sql) finds `245` fields, joins subfields `a`
and `b` to their own parent, then concatenates their text in document order.

```sh
uv run krang examples/record.xml | duckdb -list -f examples/title.sql
# node_id|title
# 7|Cats : a history /
```

## Pathways and variants

Nodes tell you what one document contains. Pathways and variants tell you what
**kind of place** each node is in, across every document you've shredded.

```xml
<a>
  <b id="foo" type="food">Foo</b>
  <b id="bar" type="food">Bar</b>
</a>
```

| Layer | Question | Here |
|---|---|---|
| **Pathway** | What structure is this? | `a/b`, once |
| **Variant** | With which attribute values? | two: `id=foo type=food` and `id=bar type=food` |
| **Node** | Which one, exactly? | every element, attribute and text, with its parent and position |

DuckDB output has a table for each, and a [Parquet folder](#parquet) a file for each:

- `nodes`: the [node columns](#node-columns) plus `variant_id`. Text and attributes
  share the variant of the element they belong to. Only the outer document has none.
- `variants`: `variant_id`, `pathway_id` and `attributes`, a list of
  `{step, name, namespace, value}` for every element along the path. `step` counts
  from 1 at the root element.
- `pathways`: `pathway_id`, a readable `path`, and the exact `steps`. Match on
  `steps` if a name could contain `/`, or if namespaces matter.

So "the text of MARC 245 $a, whatever its indicators" needs no self-joins:

```sql
SELECT n.document_id, n.value
FROM nodes n JOIN variants v USING (variant_id) JOIN pathways p USING (pathway_id)
WHERE p.path = 'record/datafield/subfield'
  AND [a.value FOR a IN v.attributes IF a.name = 'tag'] = ['245']
  AND [a.value FOR a IN v.attributes IF a.name = 'code'] = ['a']
  AND n.kind = 'text';
```

Repeats share a variant, so position isn't part of it. JSON has no attributes, so
each JSON pathway has exactly one variant.

### Too many variants?

Every attribute counts by default, so something like `id` gives nearly every
element a variant of its own. Ignore it when you query:

```sql
SELECT pathway_id, [a FOR a IN attributes IF a.name <> 'id'] AS kept, count(*) AS variants
FROM variants GROUP BY ALL;
```

Naming the attributes to keep usually works better than naming the ones to drop:
`IF a.name IN ('level', 'type')`.

To see which attributes are worth skipping, print the pathways and variants
instead of the nodes:

```sh
uv run krang examples/record.xml --pathways --variant-skip-attribute ind1 --variant-skip-attribute ind2
```

```text
    hits
       1  record xmlns="http://www.loc.gov/MARC21/slim"
       1    controlfield @tag="001"
       1    datafield @tag="245"
       1      subfield @code="a"
       1      subfield @code="b"
       1      subfield @code="c"
       1    datafield @tag="650"
       1      subfield @code="a"
       1      subfield @code="x"

4 pathways, 9 variants

attribute    values  variants if skipped
@code             4                    6
@tag              3                    7
```

Repeats become a count, and multiple documents add a `docs` column. The last table
covers the ten attributes with the most values. Skipping one may not help until you
also skip another that varies with it. This is a display, not a format to parse:
long values are cut short.

Once you know a source, leave the noise out when you shred it. **Skipped attributes
stay in `nodes`**. They just don't create variants.

```sh
uv run krang finding-aid.xml --variant-skip-attribute id --variant-skip-attribute parent -o aid.duckdb
```

In Python, use `shred(path, variant_skip_attribute=["id", "parent"])`. Names are
local names, match exactly (`ID` isn't `id`) and apply to every element.

The IDs are 64-bit hashes of the definitions, so separate shreds of the same
structure agree. A different skip list gives different variant IDs. Save a query by
its path and attributes rather than by `variant_id`.

## Choosing documents

By default, one input is one document. Use `--documents` on the CLI,
`documents=` in Python, or [`documents :=` in SQL](#select-documents-in-sql)
for multiple matches:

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

## Node columns

The CLI, Python relation, and SQL functions share these columns. Order by
`node_id` within a document. The CLI and `shred()` include `document_id` when
using selectors or SQL input. When calling the UDF directly, keep the source
key alongside any match ID. Include those keys in joins and ordering.

| Field | Meaning |
|---|---|
| `node_id`, `parent_id`, `depth` | Outer document is ID 0 at depth 0, with no parent. |
| `relationship` | `child`, `attribute`, `member`, `item`, `key`, `value`, `embedded`, or NULL for the outer document. |
| `position` | One-based within the parent and relationship. No position for attributes or the outer document. |
| `kind` | `document`; `element`, `attribute`, `text`, `comment`, `processing-instruction`; `object`, `array`, `string`, `number`, `boolean`, `null`; see [input formats](#input-formats) for additional kinds. |
| `name` | Element or attribute name, doctype, instruction target, or literal member key. Array items are unnamed. |
| `value` | Text or SQL NULL. Read with `kind`: strings are unchanged, booleans are `true`/`false`, numbers retain their exact spelling, and JSON null has kind `null`. |
| `number_token` | Original JSON number spelling, e.g. `-0` or `1.2300e+400`. |
| `namespace`, `prefix` | XML namespace URI and source prefix, when present. |
| `namespace_declarations` | Local bindings on this element only. Empty prefix means default namespace; empty URI unsets it. |
| `variant_id` | Only from `shred()`, `krang_layers`, DuckDB output and Parquet folders. See [pathways and variants](#pathways-and-variants). |

### Paths without string parsing

`with_paths(nodes)` reads one complete relation in node order and yields
Python `(Node, path)` pairs. A path is a hashable tuple of `Step` objects
with relationship, kind, name and namespace, not position or value.
Here `Node.value` restores booleans and exact numbers (`int` or `Decimal`).
Filter nodes **after** computing paths. For multiple documents first isolate
one, e.g. `nodes.filter("document_id = 1").project("* EXCLUDE (document_id)")`.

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
nodes = shred(Path("examples/embedded.json"), embedded=[page])
assert nodes.filter("node_id = 2").project("name").fetchall() == [("html_base64",)]
assert nodes.filter("node_id = 3").project("kind, parent_id").fetchall() == [("document", 2)]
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

## Output formats

### JSON Lines and tree

The CLI defaults to JSON Lines, one object per node. Unlike the relation's
text `value` column, JSON Lines prints numbers and booleans as JSON values.
`number_token` also retains the original spelling. Use `--to tree` for the
indented display shown in [Try it](#try-it).

### CSV and TSV

`krang data.csv -o nodes.tsv` shreds the input rows and cells into **nodes**;
it doesn't just change the delimiter. The CLI emits a header with the
[node columns](#node-columns), then one row per node in preorder. Fields use CSV quoting
(including doubled quotes), with comma or tab separators and CRLF row endings.

- As in Parquet, `value` uses the exact number token, lowercase `true`/`false`,
  or the original text. Namespace declarations are JSON objects in one cell.
- A missing field is `\N`; an empty string stays empty. A string starting with
  a backslash gets one extra leading backslash. After CSV parsing, decode an
  exact `\N` as null, then remove one backslash from any doubled leading pair.

For native DuckDB output in Python, use `nodes.write_csv("nodes.csv", header=True)`
or `nodes.write_csv("nodes.tsv", sep="\t", header=True)`. Use the CLI for
the null escaping and namespace encoding described above.

### DuckDB

The CLI creates a **new** database with `nodes`, `pathways` and `variants` tables.
`nodes` uses the same columns and value representation as [Parquet](#parquet),
including a map for namespace declarations, plus the
[`variant_id`](#pathways-and-variants) that links it to the other two. Order by `node_id` within each document.
No stdout, append or overwrite.

```sh
uv run krang examples/animals.xml -o animals.duckdb
duckdb -readonly animals.duckdb -c "SELECT node_id, parent_id, value FROM nodes WHERE name = 'animal' ORDER BY node_id"
```

In Python, use `register_udf(db)` on a file-backed connection and create the
tables [with SQL](#load-nodes-pathways-and-variants). A
[Parquet folder](#parquet) holds the same three. The other formats hold a single
table, so they only contain nodes.

### Parquet

The CLI uses DuckDB COPY. Use `--to parquet` without an output path for binary stdout.

```sh
uv run krang examples/record.xml -o record.parquet
printf '%s\n' '["42",42,false,null]' | uv run krang --to parquet > values.parquet
duckdb -list -c "SELECT node_id, kind, value FROM 'values.parquet' WHERE depth = 2"
```

Parquet uses the [node columns](#node-columns), including a map for namespace
declarations and exact text for numbers. The CLI writes Zstandard-compressed
Parquet with DuckDB. In Python, use `nodes.write_parquet("nodes.parquet", compression="zstd")`.
Neither requires PyArrow.

For [pathways and variants](#pathways-and-variants) too, write to a new folder by
ending the path with a slash:

```sh
mkdir shreds
uv run krang examples/record.xml -o shreds/first/
uv run krang examples/animals.xml -o shreds/second/
```

Each folder gets `nodes.parquet`, `pathways.parquet` and `variants.parquet`. Here
`nodes` includes `variant_id`. Runs don't need to coordinate, so you can shred in
parallel and read the folders together. Different runs repeat the definitions they
share, so read those with `DISTINCT`:

```sql
SELECT path, count(*) FROM 'shreds/*/nodes.parquet'
JOIN (SELECT DISTINCT * FROM 'shreds/*/variants.parquet') USING (variant_id)
JOIN (SELECT DISTINCT * FROM 'shreds/*/pathways.parquet') USING (pathway_id)
WHERE kind = 'element' GROUP BY path;
```

`document_id` is only there with `--documents` or `--sql`. Use `--sql` with your own
record IDs if you'll combine runs.

## Current limitations

- Both `shred()` and the CLI read files with DuckDB `read_blob`. Streams,
  including stdin, are buffered into a single parameter.
  The Python UDF returns all the nodes of an **input value** at once, including
  all matches for `--documents`. XPath uses an in-memory projection of the
  parsed tree; JSONPath runs on the decoded JSON, not DuckDB's normalized
  JSON values. For large collections prefer row-oriented `--sql` inputs.
  This is not bounded-memory streaming of one huge file.
- The UDF hands DuckDB one JSON text per input value, which is about three times
  faster than returning structs. DuckDB unpacks it, then writes database tables or
  uses COPY for Parquet, CSV and TSV. JSON Lines and tree output render fetched batches
  in Python to preserve number tokens, booleans and escaped surrogates.
- Expat parses XML incrementally inside the UDF. Text, including indentation
  and tails, is coalesced between markup boundaries, not stripped. DTDs are
  rejected; external entities are never fetched.
- JSON is decoded **one whole document at a time** with Python's JSON decoder,
  then walked iteratively. Duplicate keys, order, and empty containers survive.
  Decoder nesting limits and Python's `Decimal` exponent range apply. A root
  array is one document unless selected. Use DuckDB readers via `--sql` for JSON Lines input.
- A parse failure raises a `duckdb.Error` at query time, before `shred()`
  returns. DuckDB text columns require valid UTF-8; only the CLI's JSON Lines
  and tree renderers can escape lone surrogates. The CLI reports errors on
  stderr and exits nonzero. Discard partial stdout on failure; use
  `set -o pipefail` in shell pipelines.

## Development

Run `uv run --all-extras python -m unittest` for the full suite, or
`uv run python -m unittest` for the base install. `uv build` builds
the distribution.
