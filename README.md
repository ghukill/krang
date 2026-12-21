# Krang

Shred XML, JSON, CSV, TSV, HTML, YAML or TOML into a stream of nodes.
Treat the whole input as one document or [select documents](#selecting-documents)
inside a larger file.
No schema, field mapping or database required. Each occurrence gets a parent
pointer, so you can ask new questions later without parsing a flattened key or
reopening the document. A string containing another document? [Shred it in
place](#embedded-documents) without losing the original value.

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
uv run --extra parquet krang examples/record.xml -o record.parquet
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
Don't use the input or rules file as the output. Text sent to stdout streams
as nodes arrive and can be partial on failure; check the exit status.

With the DuckDB CLI on macOS or Linux, derive a MARC title entirely from the
shred. [The query](examples/title.sql) finds `245` fields, joins subfields `a`
and `b` to their own parent, then concatenates their text in document order.

```sh
uv run krang examples/record.xml | duckdb -list -f examples/title.sql
# document_id|node_id|title
# 1|7|Cats : a history /
```

## Install

Krang requires Python 3.11+. DuckDB, XPath and JSONPath support are included.
The DuckDB CLI and `jq` are separate, optional tools. HTML, YAML and TOML input
and Parquet output require extras.

From a neighboring Python project, `uv add ../krang` installs both the library
and `uv run krang`. For a standalone command, run `uv tool install .` in this
checkout. `python -m krang` works in an environment with Krang installed.

## Selecting documents

By default, even a JSON array is **one** document. Use `--documents` to shred
each match as a standalone document instead. The wrapper and unmatched siblings
are omitted. For example, these commands each produce three documents:

```sh
uv run krang examples/animals.xml --documents '/foo/bar' --to tree
uv run krang examples/animals.json --documents '$.foo.bar[*]' -o bars.duckdb
printf '<main><p>A<p>B<p>C' | uv run --extra html krang -f html --documents 'main > p' --to tree
```

```python
from krang import shred

for node in shred(b'{"results":[{"title":"Cats"},{"title":"Dogs"}]}',
                  documents="$.results[*]"):
    if node.name == "title":
        print(node.document_id, node.node_id, node.value)
# 1 2 Cats
# 2 2 Dogs
```

- **XML (XPath 1.0):** select elements, e.g. `//record[@type="book"]`.
  Prefixes declared on the input root are available in the query. Unprefixed
  names match no-namespace elements. For a default namespace, try
  `/*/*[local-name()="record" and namespace-uri()="urn:books"]`. Selected
  roots carry inherited namespace bindings. Text after the element is excluded.
- **JSON (JSONPath):** select any values, e.g. `$[*]` or `$.results[?@.active == true]`.
  A selected value has no enclosing member name or array index. Named steps
  and wildcards preserve duplicate occurrences. Filters use the query engine's
  numeric comparisons and last-key lookup; output preserves exact number tokens
  and duplicate keys.
- **HTML (CSS, requires `krang[html]`):** select elements in the parsed HTML5
  tree, e.g. `article.result`. No new `html` or `body` wrapper is added.

Matches are emitted in selector order, including overlapping matches. Each
starts at `0 document` and has its own one-based `document_id`. The tree
display labels these roots `0 document [1]`, `0 document [2]`, etc.
Embedded rules are relative to each match; embedded nodes keep the containing
document's ID. Invalid selectors, unsupported input formats and zero matches
are errors.

Simple absolute XML paths like `/collection/record` or `/collection/*` stream
as the file is read. Other XPath queries (including `//record`, predicates
and prefixed names), JSONPath and CSS require the input in memory.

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
| `html` | `krang[html]` | html5lib's HTML5 tree, including implied elements, comments, SVG namespaces and a `doctype` node with optional `publicId` and `systemId` attributes. No scripts run or resources fetched. |
| `yaml` | `krang[yaml]` | PyYAML events for one document. `mapping` holds ordered `pair` items with separate `key` and `value` children. Sequences are arrays. `scalar` values are strings; explicit tags, anchors and scalar styles are attributes. `alias` stores the anchor name. No type inference, alias expansion, merges or object construction. |
| `toml` | `krang[toml]` | TOMLKit tables and arrays in source order, strings and booleans, plus `toml-integer`, `toml-float`, `toml-date`, `toml-time` and `toml-datetime` with literal text values. Dotted keys can produce repeated table occurrences rather than a merged dictionary. |

These are parser results, not a source round trip. HTML recovers from markup
errors and can insert or move elements. YAML and TOML comments aren't nodes.

```sh
printf 'id,id\n007,\n' | uv run krang -f csv -t tree
printf 'id\tname\n007\tCats\n' | uv run krang -f tsv -t tree
printf '<p>before<br>after' | uv run --extra html krang -f html -t tree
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

`shred(source, *, format=None, documents=None, embedded=(), on_skip=None)` accepts
literal `str` or `bytes`, a `Path`, or an open stream. Caller-owned streams
stay open. Omit the CLI filename or use `-` for stdin.

`shred` yields `Node` objects in preorder. Within each document, node IDs are
contiguous and start at zero. **Join on both `document_id` and `node_id`**
when looking up a parent by `parent_id`. Supply an additional source ID when
combining separate invocations.

| Field | Meaning |
|---|---|
| `document_id` | One-based document number within this invocation; 1 without `--documents`. |
| `node_id`, `parent_id`, `depth` | Each outer document has node ID 0 at depth 0, with no parent. |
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
uv run --extra html krang examples/embedded.json --embedded examples/embedded-rules.json --to tree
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

The writer creates a **new** database with one `nodes` table, using the same
columns and value representation as [Parquet](#parquet), including a map for
namespace declarations. Use `ORDER BY document_id, node_id` to read document order.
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

Install `krang[parquet]` (e.g. `uv tool install '.[parquet]'` from this checkout),
or use `uv run --extra parquet` here. Use `--to parquet` without an output path
for binary stdout.

```sh
uv run --extra parquet krang examples/record.xml -o record.parquet
printf '%s\n' '["42",42,false,null]' | uv run --extra parquet krang --to parquet > values.parquet
duckdb -list -c "SELECT node_id, kind, value FROM 'values.parquet' WHERE depth = 2"
```

The library writes the same `Node` iterator, without a JSON round trip:

```python
from pathlib import Path
from krang import shred, write_parquet

write_parquet(shred(Path("examples/record.xml")), "record.parquet")
```

`write_parquet(nodes, destination, *, row_group_size=100_000)` consumes the
iterator in batches. Pass one complete invocation per file.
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

- XML is read incrementally with Expat. Text, including indentation and tails,
  is coalesced between markup boundaries, not stripped. Memory includes the
  open ancestry, a batch of nodes, and the current text run. DTDs are rejected;
  external entities are never fetched.
- JSON is decoded **one whole input at a time** with Python's JSON decoder,
  then walked iteratively. Duplicate keys, order, and empty containers survive.
  Decoder nesting limits and Python's `Decimal` exponent range apply. A root
  array is one document unless you select its items. JSON Lines is output,
  not input.
- Consume the iterator to exhaustion to validate the whole document. Invalid or
  unsupported documents raise `krang.ShredError`; file errors raise `OSError`.
  The CLI reports errors on stderr and exits nonzero. Discard partial output on
  failure; use `set -o pipefail` in shell pipelines.

Run `uv run --all-extras python -m unittest` for the full suite, or
`uv run python -m unittest` for the base install. `uv build` builds
the distribution.
