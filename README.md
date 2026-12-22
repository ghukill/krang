# Krang

## Overview

Krang is a format- and schema-agnostic library for extracting information from
structured documents. It converts XML, JSON, HTML, CSV, TSV, YAML and TOML to a
shared, normalized structure, stored as ordered rows in [DuckDB](https://duckdb.org),
with little to no data loss.

```sh
echo '<food type="fruit"><weight>150</weight><weight>150</weight></food>' | krang -t tree
# 0 document
#   1 element food
#     2 attribute type = "fruit"
#     3 element weight
#       4 text = "150"
#     5 element weight
#       6 text = "150"

echo '{"type": "fruit", "weights": [150, 150], "price": 2.50}' | krang -t tree
# 0 document
#   1 object
#     2 string "type" = "fruit"
#     3 array "weights"
#       4 number [1] = 150
#       5 number [2] = 150
#     6 number "price" = 2.50
```

Order, repeated values and the original spelling of numbers are preserved. Krang does
not interpret field names or values.

Each line above is one row in the `nodes` table. The `variants` and `pathways` tables
describe where nodes occur:

```sql
CREATE TABLE nodes (              -- one row per occurrence
    document_id   BIGINT,         -- only present with documents= or sql=
    node_id       BIGINT,         -- unique within a document; 0 is the document itself
    parent_id     BIGINT,         -- node_id of the parent, in the same document
    relationship  VARCHAR,        -- child, attribute, member, item, key, value, embedded
    position      BIGINT,         -- 1, 2, 3... among siblings, including text
    depth         INTEGER,
    kind          VARCHAR,        -- element, attribute, text, object, array, string, number...
    name          VARCHAR,        -- element name, attribute name or key
    value         VARCHAR,        -- exact text, not trimmed or rounded
    number_token  VARCHAR,        -- JSON number as written
    namespace     VARCHAR,
    prefix        VARCHAR,
    namespace_declarations MAP(VARCHAR, VARCHAR),
    variant_id    UBIGINT
);
CREATE TABLE variants (           -- a pathway plus its attribute values: food[type=fruit]/weight
    variant_id    UBIGINT,
    pathway_id    UBIGINT,
    attributes    STRUCT(step INTEGER, name VARCHAR, namespace VARCHAR, value VARCHAR)[]
);
CREATE TABLE pathways (           -- a distinct structural path: food/weight
    pathway_id    UBIGINT,
    path          VARCHAR,
    steps         STRUCT(relationship VARCHAR, kind VARCHAR, name VARCHAR, namespace VARCHAR)[]
);
```

When storing multiple documents, add your own record key and include it in every join
on `node_id` or `parent_id`.

The original file cannot be reproduced byte for byte. YAML and TOML comments are not
kept, and HTML parsing can add or move elements to correct invalid markup.

## Installation

Requires Python 3.11+. DuckDB is installed as a dependency.

```sh
# install the krang command
uv tool install git+https://github.com/ghukill/krang

# add the library to a project
uv add git+https://github.com/ghukill/krang

# include YAML and TOML support
uv add "krang[yaml,toml] @ git+https://github.com/ghukill/krang"

# run from a checkout
uv run krang --help
uv run --all-extras python -m unittest
```

## Contexts

Krang can be used from Python, SQL or the command line. The examples below use this file:

```sh
cat > /tmp/foods.xml <<'XML'
<foods>
  <food type="fruit"><name>apple</name><weight>150</weight><weight>150</weight></food>
  <food type="vegetable"><name>carrot</name><weight>60</weight></food>
</foods>
XML
```

### Python

`shred()` returns a DuckDB relation.

```python
from pathlib import Path
from krang import shred

# pass a Path to read a file; strings and bytes are treated as documents
nodes = shred(Path("/tmp/foods.xml"))

print(nodes.filter("name = 'type'").order("node_id").project("node_id, value").fetchall())
# [(4, 'fruit'), (13, 'vegetable')]

# join to variants and pathways
print(nodes.query("nodes", """
    SELECT path, value, count(*)
    FROM nodes JOIN variants USING (variant_id) JOIN pathways USING (pathway_id)
    WHERE kind = 'text' AND path = 'foods/food/weight'
    GROUP BY ALL ORDER BY ALL
""").fetchall())
# [('foods/food/weight', '150', 2), ('foods/food/weight', '60', 1)]

nodes.write_parquet("/tmp/nodes.parquet")
```

```python
# XML and JSON are detected; other formats must be specified
shred("name,weight\napple,150\n", format="csv")
shred("<p>peas<br>beans", format="html")

# duplicate keys and exact numbers are preserved
prices = shred('{"price": 2.50, "price": -0, "price": 1e400}')
print(prices.filter("name = 'price'").order("node_id").project("value").fetchall())
# [('2.50',), ('-0',), ('1e400',)]
```

```python
# split one file into multiple documents, with XPath for XML and HTML or JSONPath for JSON
foods = shred(Path("/tmp/foods.xml"), documents="/foods/food")

# node_id restarts at 0 in each document, so use it together with document_id
texts = foods.filter("kind = 'text'").order("document_id, node_id")
print(texts.project("document_id, node_id, value").fetchall())
# [(1, 4, 'apple'), (1, 6, '150'), (1, 8, '150'), (2, 4, 'carrot'), (2, 6, '60')]
```

```python
from krang import Rule, Step, with_paths

# parse a document embedded in a value: here, Base64-encoded HTML in a JSON string
source = '{"html": "PHA+cGVhczxicj5iZWFucw=="}'

# with_paths() returns the exact steps to each node
for node, path in with_paths(shred(source)):
    if node.name == "html":
        print(*path, sep="\n")
# Step(relationship='child', kind='object', name=None, namespace=None)
# Step(relationship='member', kind='string', name='html', namespace=None)

page = Rule(
    path=(Step("child", "object", None, None), Step("member", "string", "html", None)),
    handlers=("base64",),  # also "url", ("zip", "page.html") and ("tar", "page.html")
    format="html",
)

# the original string is kept, and the parsed document is added as its child
# values that cannot be parsed are left unchanged and reported to on_skip
nodes = shred(source, embedded=[page], on_skip=print)
print(nodes.filter("kind = 'text'").order("node_id").project("value").fetchall())
# [('peas',), ('beans',)]
```

### SQL

Register the Krang functions on an existing DuckDB connection:

```python
import duckdb
from krang import register_udf

db = duckdb.connect()
register_udf(db)  # once per connection
```

Alternatively, `krang shell` starts the DuckDB CLI with the functions registered. It
requires the `duckdb` 2.x executable and its `quack` extension.

```sql
-- krang_rows() returns one row per node
SELECT node_id, parent_id, kind, name, value
FROM krang_rows('{"name": "pear", "weights": [180, 180]}', 'json');
-- node_id | parent_id | kind     | name    | value
-- 0       | NULL      | document | NULL    | NULL
-- 1       | 0         | object   | NULL    | NULL
-- 2       | 1         | string   | name    | pear
-- 3       | 1         | array    | weights | NULL
-- 4       | 3         | number   | NULL    | 180
-- 5       | 3         | number   | NULL    | 180
```

```sql
-- shred a column of documents, which can have different formats
CREATE TABLE records AS FROM (VALUES
    (1, 'xml',  '<food type="fruit"><name>pear</name></food>'),
    (2, 'xml',  '<food type="vegetable"><name>onion</name></food>'),
    (3, 'json', '{"type": "fruit", "name": "plum"}')
) AS t(record_id, fmt, payload);

-- include the record's own key, because node_id is only unique within a document
SELECT r.record_id, n.node_id, n.kind, n.value
FROM records r, krang_rows(r.payload, r.fmt) n
WHERE n.value IS NOT NULL
ORDER BY ALL;
-- record_id | node_id | kind      | value
-- 1         | 2       | attribute | fruit
-- 1         | 4       | text      | pear
-- 2         | 2       | attribute | vegetable
-- 2         | 4       | text      | onion
-- 3         | 2       | string    | fruit
-- 3         | 3       | string    | plum

COPY records TO '/tmp/records.parquet';
```

```sql
-- split one file into multiple documents
-- for XML namespaces, also pass namespaces := map {'prefix': 'uri'}
SELECT n.document_id, n.value
FROM read_blob('/tmp/foods.xml') f,
     krang_rows(f.content, 'xml', documents := '/foods/food') n
WHERE n.name = 'type'
ORDER BY ALL;
-- document_id | value
-- 1           | fruit
-- 2           | vegetable
```

```sql
-- krang_layers() returns nodes, variants and pathways from one parse
CREATE TEMP TABLE shreds AS
SELECT record_id, krang_layers(payload, fmt) AS layers FROM records;

-- nodes need the record key
CREATE TABLE nodes AS
SELECT record_id, unnest(layers.nodes, recursive := true) FROM shreds;

-- variants and pathways do not: their IDs are the same in every document, so use DISTINCT
CREATE TABLE variants AS
SELECT DISTINCT * FROM (SELECT unnest(layers.variants, max_depth := 2) FROM shreds);

CREATE TABLE pathways AS
SELECT DISTINCT * FROM (SELECT unnest(layers.pathways, max_depth := 2) FROM shreds);

-- select by path, with the attributes stored in variants
SELECT record_id, attributes[1].value AS type, value AS name
FROM nodes JOIN variants USING (variant_id) JOIN pathways USING (pathway_id)
WHERE path = 'food/name' AND kind = 'text'
ORDER BY ALL;
-- record_id | type      | name
-- 1         | fruit     | pear
-- 2         | vegetable | onion

-- join nodes to their parents, matching on the record key and the node ID
SELECT record_id, parent.name, child.value
FROM nodes child JOIN nodes parent USING (record_id)
WHERE child.parent_id = parent.node_id AND child.kind = 'text'
ORDER BY ALL;
-- record_id | name | value
-- 1         | name | pear
-- 2         | name | onion
```

### CLI

`krang` reads a file or stdin and writes JSON Lines to stdout by default.

```sh
# one JSON object per node
krang /tmp/foods.xml | jq -r 'select(.name == "type") | .value'
# fruit
# vegetable

# XML and JSON are detected on stdin; specify other formats with -f
printf 'name,weight\napple,150\n' | krang -f csv -t tree
# 0 document
#   1 array
#     2 array [1]
#       3 string [1] = "name"
#       4 string [2] = "weight"
#     5 array [2]
#       6 string [1] = "apple"
#       7 string [2] = "150"

# count pathways and variants
krang /tmp/foods.xml --pathways
#     hits
#        1  foods
#        1    food @type="fruit"
#        1      name
#        2      weight
#        1    food @type="vegetable"
#        1      name
#        1      weight
#
# 4 pathways, 7 variants
#
# attribute    values  variants if skipped
# @type             2                    4
```

```sh
# write nodes only; the extension sets the format: jsonl, csv, tsv or parquet
krang /tmp/foods.xml -o /tmp/foods.csv

# write nodes, variants and pathways to a new DuckDB file or a new folder of Parquet files
krang /tmp/foods.xml -o /tmp/foods.duckdb
krang /tmp/foods.xml -o /tmp/foods/

# exclude attributes from variants; they are still stored in nodes
# separate names with commas, or set another separator with --variant-skip-delimiter
krang /tmp/foods.xml --variant-skip-attribute id,type -o /tmp/foods-skip.duckdb
```

```sh
# split one file into multiple documents
krang /tmp/foods.xml --documents /foods/food -o /tmp/split.parquet

# read one document per row from a DuckDB query; only run trusted SQL
krang --sql "SELECT record_id AS document_id, payload AS document FROM '/tmp/records.parquet'" -t tree
# 0 document [1]
#   1 element food
#     2 attribute type = "fruit"
#     3 element name
#       4 text = "pear"
# 0 document [2]
#   1 element food
#     2 attribute type = "vegetable"
#     3 element name
#       4 text = "onion"
# 0 document [3]
#   1 object
#     2 string "type" = "fruit"
#     3 string "name" = "plum"

# parse embedded documents, with rules in a JSON file (run from a checkout)
krang examples/embedded.json --embedded examples/embedded-rules.json -t tree
```

```sh
# browse a DuckDB output in a local web viewer
krang explore /tmp/foods.duckdb

# list all options
krang --help
```
