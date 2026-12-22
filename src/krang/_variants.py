"""Describe where nodes occur: pathways (structure) and variants (attributes).

A pathway is the structural path of a node. A variant is a pathway plus the
attribute values on every element along it. Both are defined by a JSON text
that DuckDB can parse, and identified by a hash of that text. Separate loads
therefore agree on IDs without coordinating.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from hashlib import blake2b
from json import JSONEncoder
from typing import cast

from ._model import Node, Step

# Escaped ASCII, no whitespace. Changing the text changes every stored ID.
_json = JSONEncoder(separators=(",", ":")).encode


def _hash(text: str) -> int:
    return int.from_bytes(blake2b(text.encode("ascii"), digest_size=8).digest())


def skip_names(names: str | Iterable[str]) -> frozenset[str]:
    names = frozenset((names,) if isinstance(names, str) else names)
    if any(not isinstance(name, str) or not name for name in names):
        raise ValueError("variant_skip_attribute expects nonempty attribute names")
    return names


def _label(step: Step) -> str:
    # For people to read. The steps are the identity, not this text.
    if step.kind == "attribute":
        return f"@{step.name}"
    if step.name is not None:
        return step.name
    return "[]" if step.relationship == "item" else f"#{step.kind}"


@dataclass(eq=False, slots=True)
class _Pathway:
    pathway_id: int
    path: str
    steps: str


@dataclass(eq=False, slots=True)
class _Place:
    """One pathway and set of attribute values within a document."""

    pathway: _Pathway
    attributes: str
    variant_id: int | None


_ROOT = _Place(_Pathway(0, "", ""), "", None)


class Definitions:
    """Collect the distinct pathways and variants used by some documents."""

    def __init__(self, skip: frozenset[str] = frozenset()) -> None:
        self._skip = skip
        self._steps: dict[tuple[_Pathway, Step], _Pathway] = {}
        self._pathways: dict[int, _Pathway] = {}
        self._variants: dict[int, _Place] = {}

    def assign(self, nodes: Sequence[Node]) -> list[int | None]:
        """Return a variant ID for each node of one complete shred.

        Text and attributes belong to their parent's variant. The document root
        has none. Skipped attributes only leave the variant, never the nodes.
        """
        # An embedded document can sit between two attributes of one element,
        # so collect them all before describing anything below it.
        own: dict[int, list[Node]] = {}
        for node in nodes:
            if node.kind == "attribute" and node.name not in self._skip:
                parent = nodes[cast(int, node.parent_id)]
                if parent.kind == "element":
                    own.setdefault(parent.node_id, []).append(node)

        ids = []
        lineage: list[_Place] = []
        places: dict[tuple[_Place, Step, str], _Place] = {}
        for node in nodes:
            del lineage[node.depth :]
            if node.relationship is None:
                place = _ROOT
            else:
                parent = lineage[-1]
                step = Step(node.relationship, node.kind, node.name, node.namespace)
                found = own.get(node.node_id)
                attributes = _attributes(node.depth, found) if found else ""
                key = (parent, step, attributes)
                place = places.get(key)
                if place is None:
                    place = places[key] = self._place(parent, step, attributes)
            lineage.append(place)
            ids.append(place.variant_id)
        return ids

    def _place(self, parent: _Place, step: Step, own: str) -> _Place:
        pathway = self._steps.get((parent.pathway, step))
        if pathway is None:
            above = parent.pathway
            steps = _join(above.steps, _json(step._asdict()))
            path = f"{above.path}/{_label(step)}" if above.steps else _label(step)
            pathway = _Pathway(_hash(f"[{steps}]"), path, steps)
            self._steps[above, step] = pathway
        attributes = _join(parent.attributes, own)
        if step.kind in ("attribute", "text"):
            # Keep the full steps in case an embedded document starts here.
            return _Place(pathway, attributes, parent.variant_id)
        variant_id = _hash(f"[{pathway.steps}][{attributes}]")
        place = _Place(pathway, attributes, variant_id)
        self._pathways[pathway.pathway_id] = pathway
        self._variants[variant_id] = place
        return place

    def pathways_json(self) -> str:
        return _array(
            f'{{"pathway_id":{p.pathway_id},"path":{_json(p.path)},"steps":[{p.steps}]}}'
            for p in self._pathways.values()
        )

    def variants_json(self) -> str:
        return _array(
            f'{{"variant_id":{v.variant_id},"pathway_id":{v.pathway.pathway_id},'
            f'"attributes":[{v.attributes}]}}'
            for v in self._variants.values()
        )


def _attributes(step: int, nodes: list[Node]) -> str:
    # Attribute order isn't meaningful in XML. Step is a one-based index into
    # the pathway's steps, because lineages can repeat an attribute name.
    return ",".join(
        _json(
            {
                "step": step,
                "name": node.name,
                "namespace": node.namespace,
                "value": node.value,
            }
        )
        for node in sorted(nodes, key=lambda n: (n.name, n.namespace or ""))
    )


def _join(head: str, tail: str) -> str:
    return f"{head},{tail}" if head and tail else head or tail


def _array(items: Iterable[str]) -> str:
    return f"[{','.join(items)}]"
