"""Canonical JSON and digests, byte-identical to Terraform's ``jsonencode``.

The lock stores every entry's ``compiled`` object together with ``sha256(canonical(compiled))``, and
``edh-on-aws/infra`` recomputes ``sha256(jsonencode(entry.compiled))`` in a precondition. Both sides agree when:

- object keys are sorted and the separators are ``,`` and ``:`` without spaces;
- strings are ASCII, and ``<``, ``>`` and ``&`` are written ``\\u003c``, ``\\u003e`` and ``\\u0026`` (Go's
  encoder does this for HTML safety);
- the only control characters are ``\\n`` and ``\\t`` (Go before 1.22 wrote ``\\b`` and ``\\f`` as
  ``\\u0008`` and ``\\u000c``, Python writes ``\\b`` and ``\\f``; ``\\r`` and DEL are refused as well);
- numbers are integers (no floats anywhere, so no formatting differences).

``canonical_problems`` lists what breaks these rules; ``canonical_json`` refuses such values.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

DIGEST_PREFIX = "sha256:"
_ALLOWED_CONTROLS = frozenset("\n\t")


def _escape_pointer(token: Any) -> str:
    return str(token).replace("~", "~0").replace("/", "~1")


def string_problem(text: str) -> str | None:
    """Why a string cannot appear in canonical JSON, or None."""
    for char in text:
        code = ord(char)
        if code > 0x7E:
            if code == 0x7F:
                return "contains the DEL control character"
            return f"contains the non-ASCII character {char!r} (U+{code:04X}); compiled entries are ASCII only"
        if code < 0x20 and char not in _ALLOWED_CONTROLS:
            return f"contains the control character U+{code:04X}; only newline and tab are allowed"
    return None


def canonical_problems(value: Any, pointer: str = "") -> list:
    """``[(pointer, message)]`` for every part of ``value`` that canonical JSON cannot carry exactly."""
    problems = []
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                problems.append((pointer, f"has a non-string key {key!r}"))
                continue
            reason = string_problem(key)
            if reason:
                problems.append((f"{pointer}/{_escape_pointer(key)}", f"key {reason}"))
            problems += canonical_problems(item, f"{pointer}/{_escape_pointer(key)}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            problems += canonical_problems(item, f"{pointer}/{index}")
    elif isinstance(value, str):
        reason = string_problem(value)
        if reason:
            problems.append((pointer, reason))
    elif isinstance(value, bool) or value is None:
        pass
    elif isinstance(value, int):
        pass
    elif isinstance(value, float):
        problems.append((pointer, f"is the number {value!r}: no floats in the catalog (quote decimals as strings)"))
    else:
        problems.append((pointer, f"has the unsupported type {type(value).__name__}"))
    return problems


def canonical_json(value: Any) -> str:
    """The canonical form of ``value``. Raises ValueError when ``value`` breaks the canonical rules."""
    problems = canonical_problems(value)
    if problems:
        pointer, message = problems[0]
        raise ValueError(f"{pointer or '/'} {message}")
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    # <, > and & can only occur inside strings, so a plain replacement is exact.
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest(value: Any) -> str:
    """``sha256:<64 hex>`` of the canonical JSON of ``value``."""
    return DIGEST_PREFIX + sha256_hex(canonical_json(value))


def short(digest_text: str, length: int = 12) -> str:
    """The first ``length`` hex characters of a ``sha256:<hex>`` digest."""
    text = str(digest_text or "")
    if text.startswith(DIGEST_PREFIX):
        text = text[len(DIGEST_PREFIX):]
    return text[:length]


def file_sha256(path) -> str:
    """Hex SHA-256 of a file's bytes (the ``sources`` list of the lock)."""
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def catalog_digest(lock: dict) -> str:
    """The lock's ``catalog_digest``: sha256 over the sorted lines ``<id>:<digest>`` of every entry and pipeline
    (their ids are distinct), plus ``@images:``, ``@scopes:`` and ``@kinds:`` lines with the digests of the image
    keys, the read scopes and the kinds' attributes. Each line ends with a newline."""
    lines = [f"{eid}:{e['digest']}" for eid, e in lock["entries"].items()]
    lines += [f"{pid}:{p['digest']}" for pid, p in lock["pipelines"].items()]
    lines.append(f"@images:{digest(lock['images'])}")
    lines.append(f"@scopes:{digest(lock['scopes'])}")
    lines.append(f"@kinds:{digest({k: v['attributes'] for k, v in lock['kinds'].items()})}")
    return DIGEST_PREFIX + sha256_hex("".join(line + "\n" for line in sorted(lines)))


def pretty(value: Any) -> str:
    """The deterministic file form of a lock: sorted keys, two-space indent, ASCII, trailing newline.

    The file form is for reading and diffs; digests are always computed over ``canonical_json``.
    """
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
