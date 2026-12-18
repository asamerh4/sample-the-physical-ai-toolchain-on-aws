"""Typed setting values: check a catalog value, parse a command-line value, render an environment string.

Every setting becomes one environment variable. The types and how they render:

=========== ================================================= ==========================================
Type        Constraints                                       Rendered
=========== ================================================= ==========================================
string      ``pattern``, ``max_length`` (default 2048)        as given; refused when it looks like a secret
integer     ``min``, ``max``                                  decimal
number      ``min``, ``max`` as decimal strings               as given (never parsed as a float)
boolean     ``format: "01"`` (default) or ``truefalse``       ``1``/``0`` or ``true``/``false``
enum        ``choices``                                       as given
duration    —                                                 seconds
s3-uri      ``s3://bucket/key`` (an object)                   as given
s3-prefix   ``s3://bucket/`` plus an optional ``key/``        as given
sha256      64 lowercase hex characters                       as given
=========== ================================================= ==========================================

Catalog values (defaults, preset values, pipeline ``set``) are typed YAML values: integers for ``integer``,
``true``/``false`` for ``boolean``, strings for everything else. Values from the command line are text and go
through ``parse_text``. All functions raise ValueError with a message that names the setting.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from pai.edh.catalog.names import DURATION_RE, S3_URI_RE, SHA256_RE, control_problem, duration_seconds, pattern_search

DEFAULT_MAX_LENGTH = 2048
S3_MAX_LENGTH = 1024
_DECIMAL_RE = re.compile(r"^-?[0-9]+(?:\.[0-9]+)?(?:[eE]-?[0-9]+)?\Z")
_INT_TEXT_RE = re.compile(r"^-?[0-9]+\Z")
TRUE_WORDS = frozenset({"true", "1", "yes", "on"})
FALSE_WORDS = frozenset({"false", "0", "no", "off"})


def _decimal(value) -> Decimal:
    if isinstance(value, bool):
        raise InvalidOperation
    return Decimal(str(value))


def check_s3(value: str, kind: str, label: str) -> str:
    """``kind`` is ``s3-uri`` (an object) or ``s3-prefix`` (``s3://bucket/`` or ``s3://bucket/key/``)."""
    if not isinstance(value, str) or len(value) > S3_MAX_LENGTH:
        raise ValueError(f"{label}: expected an S3 URI of at most {S3_MAX_LENGTH} characters")
    match = S3_URI_RE.match(value)
    if not match or any(c.isspace() for c in value):
        example = "s3://<bucket>/<prefix>/" if kind == "s3-prefix" else "s3://<bucket>/<key>"
        raise ValueError(f"{label}: {value!r} is not an S3 URI like {example}")
    key = match.group(2)
    if kind == "s3-prefix" and key and not key.endswith("/"):
        raise ValueError(f"{label}: an S3 prefix ends with '/' ({value}/)")
    if kind == "s3-uri" and (not key or key.endswith("/")):
        raise ValueError(f"{label}: {value!r} names a prefix, not an object")
    if "//" in key or key.startswith("/"):
        raise ValueError(f"{label}: {value!r} has an empty path segment")
    return value


def check_value(setting: dict, value, *, key: str = "value"):
    """Validate a typed catalog value against the setting's type and constraints; return it unchanged."""
    kind = setting.get("type")
    label = key
    if value is None:
        raise ValueError(f"{label}: a value is required")
    if kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{label}: expected an integer, not {value!r}")
        if setting.get("min") is not None and value < setting["min"]:
            raise ValueError(f"{label}: {value} is below the minimum {setting['min']}")
        if setting.get("max") is not None and value > setting["max"]:
            raise ValueError(f"{label}: {value} is above the maximum {setting['max']}")
        return value
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{label}: expected true or false, not {value!r}")
        return value
    if not isinstance(value, str):
        raise ValueError(f"{label}: expected a string, not {value!r}")
    problem = control_problem(value, allow_newline=kind == "string")
    if problem:
        raise ValueError(f"{label}: the value {problem}")
    if kind == "number":
        if not _DECIMAL_RE.match(value):
            raise ValueError(f"{label}: {value!r} is not a decimal number (write it as a quoted string, '0.5')")
        number = Decimal(value)
        try:
            if setting.get("min") is not None and number < _decimal(setting["min"]):
                raise ValueError(f"{label}: {value} is below the minimum {setting['min']}")
            if setting.get("max") is not None and number > _decimal(setting["max"]):
                raise ValueError(f"{label}: {value} is above the maximum {setting['max']}")
        except InvalidOperation:
            raise ValueError(f"{label}: the setting's min or max is not a decimal number") from None
        return value
    if kind == "enum":
        choices = setting.get("choices") or []
        if value not in choices:
            raise ValueError(f"{label}: {value!r} is not one of {', '.join(choices)}")
        return value
    if kind == "duration":
        if not DURATION_RE.match(value):
            raise ValueError(f"{label}: {value!r} is not a duration such as 90s, 30m or 2h")
        return value
    if kind in ("s3-uri", "s3-prefix"):
        return check_s3(value, kind, label)
    if kind == "sha256":
        if not SHA256_RE.match(value):
            raise ValueError(f"{label}: expected 64 lowercase hexadecimal characters")
        return value
    if kind == "string":
        limit = setting.get("max_length") or DEFAULT_MAX_LENGTH
        if len(value) > limit:
            raise ValueError(f"{label}: at most {limit} characters (got {len(value)})")
        pattern = setting.get("pattern")
        if pattern and not pattern_search(pattern, value):
            raise ValueError(f"{label}: {value!r} does not match {pattern}")
        return value
    raise ValueError(f"{label}: unknown setting type {kind!r}")


def parse_text(setting: dict, text, *, key: str = "value"):
    """A typed value from command-line text (``--set key=text``, a prompt, an environment value)."""
    kind = setting.get("type")
    if isinstance(text, bool) or (isinstance(text, int) and not isinstance(text, bool)):
        return check_value(setting, text, key=key)  # already typed (Click options, pipeline values)
    text = "" if text is None else str(text)
    if kind == "integer":
        if not _INT_TEXT_RE.match(text.strip()):
            raise ValueError(f"{key}: {text!r} is not an integer")
        return check_value(setting, int(text.strip()), key=key)
    if kind == "boolean":
        word = text.strip().lower()
        if word in TRUE_WORDS:
            return True
        if word in FALSE_WORDS:
            return False
        raise ValueError(f"{key}: {text!r} is not true or false")
    if kind == "duration":
        try:
            seconds = duration_seconds(text.strip(), flag=key)
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        return f"{seconds}s" if seconds < 1_000_000 else text.strip()
    return check_value(setting, text, key=key)


def render(setting: dict, value) -> str:
    """The environment string of a checked value."""
    kind = setting.get("type")
    if kind == "boolean":
        if setting.get("format") == "truefalse":
            return "true" if value else "false"
        return "1" if value else "0"
    if kind == "integer":
        return str(int(value))
    if kind == "duration":
        return str(duration_seconds(value))
    return str(value)


def is_set(setting: dict, value) -> bool:
    """Whether a value counts as set for the all-or-none, at-most-one and at-least-one rules: not None, not an
    empty string, and for booleans true."""
    if value is None:
        return False
    if setting.get("type") == "boolean":
        return bool(value)
    return value != ""


def same_value(setting: dict, a, b) -> bool:
    """Typed equality (``equals`` of rules, ``when`` of next hooks): booleans never equal numbers."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if setting.get("type") == "number":
        try:
            return Decimal(str(a)) == Decimal(str(b))
        except InvalidOperation:
            return False
    return a == b
