"""Strict reading of the hand-written YAML files under ``references/``.

``read_text()`` and ``load_mapping()`` return the file's content or raise
``StrictYamlError`` with the one problem found; nothing else leaves them for
any file content. Each reader (``scheduler/universe.py``,
``scheduler/trading_calendar.py``) turns that into its own error.

Problem codes: ``UNREADABLE``, ``NOT_UTF8``, ``YAML_SYNTAX``,
``DUPLICATE_KEY``, ``SCHEMA``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import yaml
from pydantic import Field

# One line of text: not blank, no blank at either end, no control character
# (line break and tab included) and no Unicode line or paragraph separator.
# The whole value must match.
OneLineText = Annotated[
    str,
    Field(strict=True, pattern=r"^[^\s\p{Cc}](?:[^\p{Cc}\p{Zl}\p{Zp}]*[^\s\p{Cc}])?$"),
]

_MERGE_TAG = "tag:yaml.org,2002:merge"


class StrictYamlError(Exception):
    """The file was refused. ``problem`` is (code, where, detail)."""

    def __init__(self, code: str, where: str, detail: str):
        self.problem = (code, where, detail)
        super().__init__(f"{code} at {where}: {detail}")


class _DuplicateKey(yaml.constructor.ConstructorError):
    """A mapping names the same key twice."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader without aliases and merge keys, and with repeated keys refused.

    PyYAML keeps the last of a repeated key silently, and a merge key lets
    an entry take fields that are not written in it. With neither aliases
    nor merge keys, the keys of a mapping are exactly the keys written.
    """

    def compose_node(self, parent, index):
        if self.check_event(yaml.events.AliasEvent):
            event = self.peek_event()
            raise yaml.composer.ComposerError(
                None, None, "an alias is not accepted", event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key_node, _value_node in node.value:
                if key_node.tag == _MERGE_TAG:
                    raise yaml.constructor.ConstructorError(
                        None, None, "a merge key is not accepted", key_node.start_mark
                    )
                key = self.construct_object(key_node, deep=True)
                try:
                    repeated = key in seen
                    seen.add(key)
                except TypeError:  # an unhashable key; the base class reports it
                    continue
                if repeated:
                    raise _DuplicateKey(
                        None, None, f"key {key!r} is repeated", key_node.start_mark
                    )
        return super().construct_mapping(node, deep=deep)


def _line_of(error: Exception) -> str:
    mark = getattr(error, "problem_mark", None)
    return f"line {mark.line + 1}" if mark is not None else "document"


def _all_text_is_unicode(value: object) -> bool:
    """False when any text in the loaded document cannot be written as UTF-8.

    A double-quoted YAML scalar can spell a lone surrogate. Such text cannot
    be stored, printed or hashed, so the document is refused before any of
    it reaches a problem's place or the hash. The document has no aliases,
    so it is a tree and the walk ends.
    """
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, dict):
        return all(
            _all_text_is_unicode(key) and _all_text_is_unicode(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return all(_all_text_is_unicode(item) for item in value)
    return True


def a_list_with_items(value: object) -> object:
    """Field validator (mode "before") for a list that must not be empty.

    pydantic would turn a YAML !!set into a tuple: an empty set would pass
    for an empty list, and a set has no order.
    """
    if not isinstance(value, list):
        raise ValueError("a list is required")
    if not value:
        raise ValueError("at least one item is required")
    return value


def load_mapping(text: str) -> dict:
    """The YAML text as a mapping. Raises ``StrictYamlError``, nothing else."""
    try:
        raw = yaml.load(text, Loader=_UniqueKeyLoader)  # a SafeLoader subclass
        text_is_unicode = _all_text_is_unicode(raw)
    except _DuplicateKey as error:
        raise StrictYamlError(
            "DUPLICATE_KEY", _line_of(error), str(error.problem)
        ) from None
    except Exception as error:
        # Whatever the YAML reader raises: yaml.YAMLError, ValueError for the
        # date 2026-02-30, RecursionError for a document nested too deep.
        problem = getattr(error, "problem", None)
        detail = type(error).__name__ + (
            f": {problem}" if isinstance(problem, str) else ""
        )
        raise StrictYamlError("YAML_SYNTAX", _line_of(error), detail) from None

    if not isinstance(raw, dict):
        raise StrictYamlError("SCHEMA", "document", "the top level is not a mapping")
    if not text_is_unicode:
        raise StrictYamlError("SCHEMA", "document", "text that is not valid Unicode")
    return raw


def read_text(path: Path) -> str:
    """The file as text. Raises ``StrictYamlError``, nothing else."""
    where = "path"
    try:
        target = Path(path)
        if target.name.isprintable() and target.name:
            where = target.name
        data = target.read_bytes()
    except Exception as error:
        # Whatever reading raises: OSError for a missing file or a folder,
        # ValueError for a path with a NUL in it, TypeError for no path at all.
        raise StrictYamlError("UNREADABLE", where, type(error).__name__) from None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise StrictYamlError("NOT_UTF8", where, "the file is not UTF-8") from None
