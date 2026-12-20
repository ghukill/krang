"""Exact path rules and in-memory decoders for embedded documents."""

from __future__ import annotations

import base64
import io
import re
import stat
import tarfile
import zipfile
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, get_args
from urllib.parse import unquote_to_bytes

from ._model import Format, Kind, Relationship, ShredError, Step

Handler = Literal["base64", "url"] | tuple[Literal["zip", "tar"], str]
_LIMIT = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Rule:
    """Parse each string at `path` after applying `handlers` in order.

    Use steps from with_paths, relative to this document's root. Nested rules
    start over at the embedded document. Archive handlers select one member.
    """

    path: tuple[Step, ...]
    format: Format
    handlers: tuple[Handler, ...] = ()
    nested: tuple[Rule, ...] = ()

    def __post_init__(self) -> None:
        if self.format not in get_args(Format):
            raise ValueError(f"unknown embedded format: {self.format!r}")
        if not isinstance(self.path, tuple) or not self.path:
            raise ValueError("path must be a nonempty tuple of steps")
        for step in self.path:
            if not (
                isinstance(step, Step)
                and step.relationship in get_args(Relationship)
                and step.kind in get_args(Kind)
                and (step.name is None or isinstance(step.name, str))
                and (step.namespace is None or isinstance(step.namespace, str))
            ):
                raise ValueError(f"invalid path step: {step!r}")
        if self.path[-1].kind not in ("string", "attribute", "text", "scalar"):
            raise ValueError(
                "embedded path must end at a string, attribute, text or scalar"
            )
        for handler in self.handlers:
            if handler not in ("base64", "url") and not (
                isinstance(handler, tuple)
                and len(handler) == 2
                and handler[0] in ("zip", "tar")
                and isinstance(handler[1], str)
                and handler[1]
            ):
                raise ValueError(f"invalid handler: {handler!r}")
        index_rules(self.nested)


def index_rules(rules: Iterable[Rule]) -> dict[tuple[Step, ...], Rule]:
    index = {}
    for rule in rules:
        if not isinstance(rule, Rule):
            raise TypeError("expected a Rule")
        if rule.path in index:
            raise ValueError(f"duplicate embedded path: {rule.path!r}")
        index[rule.path] = rule
    return index


def _archive(data: bytes, kind: str, name: str) -> bytes:
    # No filesystem extraction, wildcard matching, link following or implicit
    # decompression of TAR. Require a single unambiguous regular member.
    buf = io.BytesIO(data)
    if kind == "zip":
        with zipfile.ZipFile(buf) as archive:
            matches = [f for f in archive.infolist() if f.orig_filename == name]
            if len(matches) != 1:
                raise ShredError("expected one matching ZIP member")
            item = matches[0]
            if (
                item.is_dir()
                or item.flag_bits & 1
                or item.file_size > _LIMIT
                or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
                or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            ):
                raise ShredError("oversized or unsupported ZIP member")
            with archive.open(item) as member:
                return member.read(_LIMIT + 1)
    with tarfile.open(fileobj=buf, mode="r:") as tar:
        entries = [m for m in tar if m.name == name]
        if len(entries) != 1:
            raise ShredError("expected one matching TAR member")
        entry = entries[0]
        if not entry.isfile() or entry.issparse() or not 0 <= entry.size <= _LIMIT:
            raise ShredError("oversized or unsupported TAR member")
        file = tar.extractfile(entry)
        if file is None:
            raise ShredError("unreadable TAR member")
        with file:
            return file.read(_LIMIT + 1)


def decode(value: str, handlers: tuple[Handler, ...]) -> bytes:
    try:
        data = value.encode("utf-8")
        for handler in handlers:
            if handler == "base64":
                data = base64.b64decode(data, validate=True)
            elif handler == "url":
                if re.search(rb"%(?![0-9a-fA-F]{2})", data):
                    raise ShredError("invalid percent escape")
                data = unquote_to_bytes(data)
            else:
                if len(data) > _LIMIT:
                    raise ShredError("oversized embedded archive")
                data = _archive(data, *handler)
        if not data or len(data) > _LIMIT:
            raise ShredError("empty or oversized embedded document")
        return data
    except ShredError:
        raise
    except (
        ValueError,
        OSError,
        EOFError,
        RuntimeError,
        tarfile.TarError,
        zipfile.BadZipFile,
        zlib.error,
    ) as exc:
        raise ShredError(f"cannot decode embedded document: {exc}") from exc
