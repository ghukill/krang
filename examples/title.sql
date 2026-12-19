-- uv run krang examples/record.xml | duckdb -list -f examples/title.sql
-- This consumer knows about MARC. The shredder doesn't.
with nodes as materialized (
    select * from read_json('/dev/stdin', format = 'newline_delimited')
)
select field.node_id, string_agg(t.value, ' ' order by sub.position, t.position) as title
from nodes field
join nodes tag on tag.parent_id = field.node_id
join nodes sub on sub.parent_id = field.node_id
join nodes code on code.parent_id = sub.node_id
join nodes t on t.parent_id = sub.node_id
where field.kind = 'element' and field.name = 'datafield'
  and tag.kind = 'attribute' and tag.name = 'tag' and tag.value = '245'
  and sub.kind = 'element' and sub.name = 'subfield'
  and code.kind = 'attribute' and code.name = 'code' and code.value in ('a', 'b')
  and t.kind = 'text'
group by field.node_id
order by field.node_id;
