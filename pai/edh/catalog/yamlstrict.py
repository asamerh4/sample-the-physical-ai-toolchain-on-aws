"""A strict YAML loader for catalog sources: the YAML 1.2 core schema, fail closed.

PyYAML (imported only here, and only when a source file is read) parses the text into events; this module builds
the data itself, so that every value means the same in every YAML implementation:

- plain scalars resolve by the YAML 1.2 core schema only: ``null``/``~``/empty, ``true``/``false``, and decimal
  integers. Strings are everything else;
- YAML 1.1 forms that other tools read differently are refused, not guessed: ``yes``/``no``/``on``/``off``/``y``
  /``n``, octal (``0755``, ``0o17``), hexadecimal, binary, ``1_000``, sexagesimal (``1:30``), dates, ``=`` and
  merge keys (``<<``). Quote them when a string is meant;
- floats are refused: the catalog has no floats (quote decimal numbers, for example ``"0.5"``);
- duplicate keys, non-string keys, anchors and aliases, explicit tags, ``%YAML``/``%TAG`` directives and more
  than one document are refused;
- the top level must be a mapping.

``load`` returns ``(data, lines)``, where ``lines`` maps the JSON pointer of every value to its 1-based line, so
that findings can name the line.
"""

from __future__ import annotations

import re
from typing import Any

from pai.edh.catalog.errors import CatalogError, EXIT_CHECKS_FAILED

_NULL = frozenset({"", "~", "null", "Null", "NULL"})
_TRUE = frozenset({"true", "True", "TRUE"})
_FALSE = frozenset({"false", "False", "FALSE"})
_YAML11_BOOL = re.compile(r"^(?:y|Y|yes|Yes|YES|n|N|no|No|NO|on|On|ON|off|Off|OFF)\Z")
_INT = re.compile(r"^[-+]?(?:0|[1-9][0-9]*)\Z")
_RADIX = re.compile(r"^[-+]?(?:0[0-9_]+|0o[0-7_]*|0x[0-9a-fA-F_]*|0b[01_]*)\Z")
_UNDERSCORE_INT = re.compile(r"^[-+]?[0-9][0-9_]*_[0-9_]*\Z")
_SEXAGESIMAL = re.compile(r"^[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?\Z")
_FLOAT = re.compile(r"^[-+]?(?:\.[0-9]+|[0-9][0-9_]*(?:\.[0-9_]*)?)(?:[eE][-+]?[0-9]+)?\Z"
                    r"|^[-+]?\.(?:inf|Inf|INF)\Z|^\.(?:nan|NaN|NAN)\Z")
_TIMESTAMP = re.compile(r"^[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}"
                        r"(?:(?:[Tt]|[ \t]+)[0-9]{1,2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]*)?"
                        r"(?:[ \t]*(?:Z|[-+][0-9]{1,2}(?::[0-9]{2})?))?)?\Z")


class YamlSourceError(CatalogError):
    """A catalog source is not valid strict YAML (exit 9). ``line`` is 1-based, or None."""

    exit_code = EXIT_CHECKS_FAILED
    kind = "yaml"

    def __init__(self, source: str, message: str, line: int | None = None):
        super().__init__(f"{source}{':' + str(line) if line else ''}: {message}")
        self.source = source
        self.line = line
        self.detail = message


def _yaml():
    try:
        import yaml  # PyYAML >= 6, a dependency of the catalog compiler only
    except ImportError as exc:  # pragma: no cover - exercised only without PyYAML
        raise CatalogError("reading catalog sources needs PyYAML 6 or later (pip install 'pyyaml>=6'); the lock "
                           "and everything that reads it need only the standard library") from exc
    return yaml


def _line(event) -> int | None:
    mark = getattr(event, "start_mark", None)
    return (mark.line + 1) if mark is not None else None


def resolve_plain(text: str):
    """The value of a plain (unquoted) scalar under the strict rules. Raises ValueError with a hint."""
    if text in _NULL:
        return None
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    if _YAML11_BOOL.match(text):
        raise ValueError(f"{text!r} is a YAML 1.1 boolean: write true or false, or quote it if a string is meant")
    if _INT.match(text):
        return int(text)
    if _RADIX.match(text) or _UNDERSCORE_INT.match(text):
        raise ValueError(f"{text!r} is an octal, hexadecimal, binary or grouped number in YAML 1.1: write a plain "
                         "decimal integer, or quote it if a string is meant")
    if _SEXAGESIMAL.match(text):
        raise ValueError(f"{text!r} is a sexagesimal number in YAML 1.1: quote it if a string is meant")
    if _FLOAT.match(text):
        raise ValueError(f"{text!r} is a float: the catalog has no floats; quote decimal numbers (\"{text}\")")
    if _TIMESTAMP.match(text):
        raise ValueError(f"{text!r} is a date in YAML 1.1: quote it")
    if text in ("=", "<<"):
        raise ValueError(f"{text!r} is a YAML 1.1 special key or value: quote it")
    return text


def _escape(token) -> str:
    return str(token).replace("~", "~0").replace("/", "~1")


class _Frame:
    __slots__ = ("container", "pointer", "key", "key_line", "seen")

    def __init__(self, container, pointer):
        self.container = container
        self.pointer = pointer
        self.key = _NO_KEY
        self.key_line = None
        self.seen = {}


_NO_KEY = object()


def load(text: str, source: str = "<text>") -> tuple:
    """Parse ``text`` strictly. Returns ``(data, lines)``. Raises YamlSourceError."""
    yaml = _yaml()
    try:
        events = list(yaml.parse(text, Loader=yaml.SafeLoader))
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        problem = " ".join(p for p in (exc.context, exc.problem) if p) or "invalid YAML"
        raise YamlSourceError(source, problem, mark.line + 1 if mark else None) from None
    except yaml.YAMLError as exc:
        raise YamlSourceError(source, str(exc)) from None

    lines: dict = {}
    stack: list = []
    root = _NO_KEY
    documents = 0

    def fail(message: str, event) -> None:
        raise YamlSourceError(source, message, _line(event))

    def place(value, event) -> str:
        """Attach ``value`` to the current container; return its pointer."""
        nonlocal root
        if not stack:
            if root is not _NO_KEY:
                fail("only one top-level value is allowed", event)
            root = value
            lines[""] = _line(event)
            return ""
        frame = stack[-1]
        if isinstance(frame.container, list):
            pointer = f"{frame.pointer}/{len(frame.container)}"
            frame.container.append(value)
        else:
            if frame.key is _NO_KEY:
                fail("internal error: a value without a key", event)
            pointer = f"{frame.pointer}/{_escape(frame.key)}"
            frame.container[frame.key] = value
            frame.key = _NO_KEY
        lines[pointer] = _line(event)
        return pointer

    for event in events:
        name = type(event).__name__
        if name in ("StreamStartEvent", "StreamEndEvent", "DocumentEndEvent"):
            continue
        if name == "DocumentStartEvent":
            documents += 1
            if documents > 1:
                fail("only one YAML document per file (remove the second '---')", event)
            if getattr(event, "version", None) or getattr(event, "tags", None):
                fail("%YAML and %TAG directives are not allowed: catalog files are YAML 1.2 core", event)
            continue
        if name == "AliasEvent":
            fail("aliases (*name) are not allowed: write the value out, or use 'extends'", event)
        if getattr(event, "anchor", None):
            fail(f"anchors (&{event.anchor}) are not allowed", event)
        if getattr(event, "tag", None) is not None:
            fail(f"explicit tags ({event.tag}) are not allowed", event)

        if name == "ScalarEvent":
            frame = stack[-1] if stack else None
            is_key = frame is not None and isinstance(frame.container, dict) and frame.key is _NO_KEY
            if is_key and event.style is None and event.value == "<<":
                fail("merge keys (<<) are not allowed: write the keys out, or use 'extends'", event)
            if event.style is None:
                try:
                    value = resolve_plain(event.value)
                except ValueError as exc:
                    fail(str(exc), event)
            else:
                value = event.value
            if is_key:
                if not isinstance(value, str):
                    fail(f"mapping keys must be strings; quote {event.value!r}", event)
                if value in frame.seen:
                    fail(f"duplicate key {value!r} (first on line {frame.seen[value]})", event)
                frame.seen[value] = _line(event)
                frame.key = value
                frame.key_line = _line(event)
                continue
            place(value, event)
        elif name in ("MappingStartEvent", "SequenceStartEvent"):
            frame = stack[-1] if stack else None
            if frame is not None and isinstance(frame.container, dict) and frame.key is _NO_KEY:
                fail("mapping keys must be strings, not collections", event)
            container = {} if name == "MappingStartEvent" else []
            pointer = place(container, event)
            stack.append(_Frame(container, pointer))
        elif name in ("MappingEndEvent", "SequenceEndEvent"):
            stack.pop()
        else:  # pragma: no cover - PyYAML has no other event types
            fail(f"unexpected YAML event {name}", event)

    if root is _NO_KEY or root is None:
        raise YamlSourceError(source, "the file is empty")
    if not isinstance(root, dict):
        raise YamlSourceError(source, "the top level must be a mapping (key: value)", 1)
    return root, lines


def load_file(path, source: str | None = None) -> tuple:
    """``load`` for a file. Refuses files that are not UTF-8."""
    label = source or str(path)
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except UnicodeDecodeError:
        raise YamlSourceError(label, "the file is not UTF-8") from None
    except OSError as exc:
        raise YamlSourceError(label, f"cannot read the file ({exc.strerror or exc})") from None
    if text.startswith("\ufeff"):
        text = text[1:]
    return load(text, label)


def dump_json_yaml(data: Any) -> str:
    """Serialize data as JSON, which is valid YAML 1.2 (the tests write synthetic sources this way)."""
    import json

    return json.dumps(data, indent=2) + "\n"
