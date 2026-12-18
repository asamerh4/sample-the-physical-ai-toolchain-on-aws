"""A small JSON Schema (draft 2020-12) validator for the catalog's own schemas, standard library only.

It implements the keywords that ``edh-on-aws/catalog/schema/*.schema.json`` use, with JSON semantics:

- ``type`` (``integer`` and ``number`` never match booleans), ``const``, ``enum`` (``false`` never equals ``0``);
- strings: ``minLength``, ``maxLength``, ``pattern`` (ECMA-262 search semantics: ``$`` matches only at the very
  end, character classes are ASCII), ``format: date-time`` (RFC 3339, asserted);
- numbers: ``minimum``, ``maximum``; arrays: ``items``, ``minItems``, ``maxItems``, ``uniqueItems``;
- objects: ``properties``, ``required``, ``additionalProperties``, ``propertyNames``, ``minProperties``,
  ``maxProperties``;
- ``allOf``, ``anyOf``, ``oneOf``, ``not``, ``if``/``then``/``else``;
- ``$ref`` to ``#/...`` in the same file and to ``<$id>#/...`` of another loaded schema; ``$defs``.

Annotations (``$schema``, ``$id``, ``$comment``, ``title``, ``description``, ``default``, ``examples``) are
ignored. Any other keyword is an error, so that a typo in a schema file cannot silently weaken it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

from pai.edh.catalog.names import compile_pattern

ANNOTATIONS = frozenset({"$schema", "$id", "$comment", "title", "description", "default", "examples", "$defs"})
KEYWORDS = frozenset({
    "$ref", "type", "const", "enum", "minLength", "maxLength", "pattern", "format", "minimum", "maximum", "items",
    "minItems", "maxItems", "uniqueItems", "properties", "required", "additionalProperties", "propertyNames",
    "minProperties", "maxProperties", "allOf", "anyOf", "oneOf", "not", "if", "then", "else",
})
_DATE_TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?"
                        r"(?:Z|[+-][0-9]{2}:[0-9]{2})\Z")
_TYPE_NAMES = {"object": "an object", "array": "a list", "string": "a string", "integer": "an integer",
               "number": "a number", "boolean": "true or false", "null": "null"}


class SchemaError(Exception):
    """A schema file is broken (unknown keyword, bad reference)."""


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _is_type(value: Any, name: str) -> bool:
    actual = _type_of(value)
    if name == "number":
        return actual in ("integer", "number")
    if name == "integer":
        return actual == "integer" or (actual == "number" and float(value).is_integer())
    return actual == name


def json_equal(a: Any, b: Any) -> bool:
    """Equality with JSON semantics: booleans never equal numbers; 1 equals 1.0."""
    ta, tb = _type_of(a), _type_of(b)
    if {ta, tb} <= {"integer", "number"}:
        return a == b
    if ta != tb:
        return False
    if ta == "array":
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    if ta == "object":
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    return a == b


def _escape(token: Any) -> str:
    return str(token).replace("~", "~0").replace("/", "~1")


def _unescape(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


def _show(value: Any) -> str:
    text = json.dumps(value, default=str)
    return text if len(text) <= 60 else text[:57] + "..."


class Registry:
    """Loaded schema documents by ``$id``."""

    def __init__(self, documents: Iterable[dict] = ()):
        self.documents: dict = {}
        for document in documents:
            self.add(document)

    def add(self, document: dict) -> None:
        sid = document.get("$id")
        if not isinstance(sid, str) or not sid:
            raise SchemaError("every schema needs an $id")
        self.documents[sid] = document

    @classmethod
    def from_dir(cls, path) -> "Registry":
        registry = cls()
        for file in sorted(Path(path).glob("*.schema.json")):
            try:
                registry.add(json.loads(file.read_text(encoding="utf-8")))
            except ValueError as exc:
                raise SchemaError(f"{file.name} is not valid JSON ({exc})") from None
        return registry

    def resolve(self, ref: str, base: dict) -> tuple:
        """``(schema, document)`` for a ``$ref`` relative to ``base`` (the document that holds the reference)."""
        target, _, fragment = ref.partition("#")
        document = base if not target else self.documents.get(target)
        if document is None:
            raise SchemaError(f"unknown schema {target!r} in $ref {ref!r}")
        node: Any = document
        for token in [t for t in fragment.split("/") if t] if fragment else []:
            token = _unescape(token)
            if isinstance(node, dict) and token in node:
                node = node[token]
            elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
                node = node[int(token)]
            else:
                raise SchemaError(f"$ref {ref!r} does not resolve")
        if not isinstance(node, (dict, bool)):
            raise SchemaError(f"$ref {ref!r} does not point at a schema")
        return node, document

    def check_keywords(self) -> list:
        """Unknown keywords in the loaded schema documents: ``[(id, pointer, keyword)]``."""
        problems = []

        def walk(node, sid, pointer, schema_position):
            if isinstance(node, dict) and schema_position:
                for key, value in node.items():
                    if key not in KEYWORDS and key not in ANNOTATIONS:
                        problems.append((sid, pointer, key))
                    if key in ("properties", "$defs"):
                        for name, sub in (value or {}).items():
                            walk(sub, sid, f"{pointer}/{key}/{_escape(name)}", True)
                    elif key in ("items", "additionalProperties", "propertyNames", "not", "if", "then", "else"):
                        walk(value, sid, f"{pointer}/{key}", True)
                    elif key in ("allOf", "anyOf", "oneOf"):
                        for index, sub in enumerate(value or []):
                            walk(sub, sid, f"{pointer}/{key}/{index}", True)

        for sid, document in self.documents.items():
            walk(document, sid, "", True)
        return problems

    def validate(self, instance: Any, ref: str) -> list:
        """``[(instance pointer, message)]`` for ``instance`` against the schema at ``ref`` (``<$id>`` or
        ``<$id>#/pointer``)."""
        target = ref.split("#", 1)[0]
        if target not in self.documents:
            raise SchemaError(f"unknown schema {target!r}")
        schema, document = self.resolve(ref, self.documents[target])
        return _Validator(self).errors(instance, schema, document, "")


class _Validator:
    def __init__(self, registry: Registry):
        self.registry = registry

    def valid(self, instance, schema, base) -> bool:
        return not self.errors(instance, schema, base, "", first=True)

    def errors(self, instance, schema, base, pointer, first=False) -> list:
        if schema is True:
            return []
        if schema is False:
            return [(pointer, "is not allowed here")]
        out: list = []

        def add(message, at=pointer):
            out.append((at, message))

        if "$ref" in schema:
            target, target_base = self.registry.resolve(schema["$ref"], base)
            out += self.errors(instance, target, target_base, pointer, first)
            if first and out:
                return out

        if "type" in schema:
            names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
            if not any(_is_type(instance, name) for name in names):
                wanted = " or ".join(_TYPE_NAMES.get(n, n) for n in names)
                add(f"must be {wanted}, not {_show(instance)}")
                return out  # further keywords would only repeat the type problem
        if "const" in schema and not json_equal(instance, schema["const"]):
            add(f"must be {_show(schema['const'])}")
        if "enum" in schema and not any(json_equal(instance, v) for v in schema["enum"]):
            add("must be one of: " + ", ".join(_show(v) for v in schema["enum"]))

        if isinstance(instance, str):
            if "minLength" in schema and len(instance) < schema["minLength"]:
                add(f"must be at least {schema['minLength']} characters")
            if "maxLength" in schema and len(instance) > schema["maxLength"]:
                add(f"must be at most {schema['maxLength']} characters (has {len(instance)})")
            if "pattern" in schema and not compile_pattern(schema["pattern"]).search(instance):
                add(f"{_show(instance)} does not match {schema['pattern']}")
            if schema.get("format") == "date-time" and not _DATE_TIME.match(instance):
                add(f"{_show(instance)} is not an RFC 3339 date-time (for example 2026-01-31T09:00:00Z)")
        if _type_of(instance) in ("integer", "number"):
            if "minimum" in schema and instance < schema["minimum"]:
                add(f"must be at least {schema['minimum']}")
            if "maximum" in schema and instance > schema["maximum"]:
                add(f"must be at most {schema['maximum']}")
        if isinstance(instance, list):
            if "minItems" in schema and len(instance) < schema["minItems"]:
                add(f"must have at least {schema['minItems']} item(s)")
            if "maxItems" in schema and len(instance) > schema["maxItems"]:
                add(f"must have at most {schema['maxItems']} item(s)")
            if schema.get("uniqueItems"):
                for i, item in enumerate(instance):
                    if any(json_equal(item, other) for other in instance[:i]):
                        add(f"lists {_show(item)} more than once")
                        break
            if "items" in schema:
                for i, item in enumerate(instance):
                    out += self.errors(item, schema["items"], base, f"{pointer}/{i}", first)
        if isinstance(instance, dict):
            for key in schema.get("required", ()):
                if key not in instance:
                    add(f"missing required key {key!r}")
            properties = schema.get("properties", {})
            for key, value in instance.items():
                at = f"{pointer}/{_escape(key)}"
                if key in properties:
                    out += self.errors(value, properties[key], base, at, first)
                elif "additionalProperties" in schema:
                    extra = schema["additionalProperties"]
                    if extra is False:
                        add(f"unknown key {key!r}", at)
                    else:
                        out += self.errors(value, extra, base, at, first)
            if "propertyNames" in schema:
                for key in instance:
                    for _, message in self.errors(key, schema["propertyNames"], base, "", first):
                        add(f"key {key!r}: {message}", f"{pointer}/{_escape(key)}")
            if "minProperties" in schema and len(instance) < schema["minProperties"]:
                add(f"must have at least {schema['minProperties']} key(s)")
            if "maxProperties" in schema and len(instance) > schema["maxProperties"]:
                add(f"must have at most {schema['maxProperties']} key(s)")

        for sub in schema.get("allOf", ()):
            out += self.errors(instance, sub, base, pointer, first)
        if "anyOf" in schema:
            if not any(self.valid(instance, sub, base) for sub in schema["anyOf"]):
                out += self._best(instance, schema["anyOf"], base, pointer, "anyOf")
        if "oneOf" in schema:
            matches = [sub for sub in schema["oneOf"] if self.valid(instance, sub, base)]
            if not matches:
                out += self._best(instance, schema["oneOf"], base, pointer, "oneOf")
            elif len(matches) > 1:
                add("matches more than one of the allowed forms")
        if "not" in schema and self.valid(instance, schema["not"], base):
            negated = schema["not"]
            if isinstance(negated, dict) and "enum" in negated:
                add(f"{_show(instance)} is a reserved name")
            elif isinstance(negated, dict) and "required" in negated:
                add("must not set " + " and ".join(repr(k) for k in negated["required"]) + " together")
            else:
                add("is not allowed here")
        if "if" in schema:
            if self.valid(instance, schema["if"], base):
                if "then" in schema:
                    out += self.errors(instance, schema["then"], base, pointer, first)
            elif "else" in schema:
                out += self.errors(instance, schema["else"], base, pointer, first)
        return out

    def _best(self, instance, branches, base, pointer, keyword) -> list:
        """The errors of the branch that fits the instance's type, or a summary."""
        fitting = []
        for sub in branches:
            target, target_base = (self.registry.resolve(sub["$ref"], base) if isinstance(sub, dict)
                                   and "$ref" in sub and len(sub) == 1 else (sub, base))
            if not isinstance(target, dict):
                continue
            if "const" in target and _type_of(target["const"]) != _type_of(instance):
                continue
            if "type" in target:
                names = target["type"] if isinstance(target["type"], list) else [target["type"]]
                if not any(_is_type(instance, n) for n in names):
                    continue
            fitting.append((target, target_base))
        if len(fitting) == 1:
            target, target_base = fitting[0]
            return self.errors(instance, target, target_base, pointer)
        forms = []
        for sub in branches:
            if isinstance(sub, dict) and "const" in sub:
                forms.append(_show(sub["const"]))
            elif isinstance(sub, dict) and "type" in sub:
                forms.append(_TYPE_NAMES.get(sub["type"], str(sub["type"])) if isinstance(sub["type"], str)
                             else "a value")
        hint = f" ({' or '.join(forms)})" if forms and len(forms) == len(branches) else ""
        return [(pointer, f"does not match any of the allowed forms{hint}")]
