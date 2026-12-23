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

Each line in this `--tree` is a "node" in krang's output.  More commonly, this would be emitted as JSONLines, parquet files, or straight to a DuckDB database file for use and analysis.
