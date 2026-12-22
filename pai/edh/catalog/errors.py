"""Errors of the job catalog. Each carries the ``pai.edh/v1`` exit code it maps to.

The exit codes are those of ``pai.edh.output`` plus two that the catalog adds:

== ================== ===========================================================================
2  ``usage``          bad values, ranges, rules, scopes or policy refusals; a lock that needs a newer CLI
4  ``not-found``      an entry or a backend is missing or not ready
8  ``conflict``       drift with ``--require-current``; a run id in use
9  ``checks-failed``  ``catalog validate`` or ``catalog compile`` found problems; ``compile --check`` is stale
10 ``run-failed``     a watched run failed (used by the run commands)
130 ``interrupted``   Ctrl-C while following a run; nothing is cancelled
== ================== ===========================================================================

Messages never contain a secret: values that look like credentials are refused before they could be quoted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

EXIT_USAGE = 2
EXIT_NOT_FOUND = 4
EXIT_CONFLICT = 8
EXIT_CHECKS_FAILED = 9
EXIT_RUN_FAILED = 10
EXIT_INTERRUPTED = 130
EXIT_NAMES = {EXIT_USAGE: "usage", EXIT_NOT_FOUND: "not-found", EXIT_CONFLICT: "conflict",
              EXIT_CHECKS_FAILED: "checks-failed", EXIT_RUN_FAILED: "run-failed", EXIT_INTERRUPTED: "interrupted"}


@dataclass(frozen=True)
class Finding:
    """One problem in a catalog source, a lock or a request.

    ``source`` is a repository-relative file (or ``entry <id>`` for merged entries), ``pointer`` a JSON pointer
    inside the document, ``rule`` a short rule key (``schema``, ``yaml``, ``settings``, ``placeholders``, ...).
    """

    source: str
    rule: str
    message: str
    pointer: str = ""
    line: int | None = None
    severity: str = "error"

    def text(self) -> str:
        where = self.source + (f":{self.line}" if self.line else "")
        at = f" {self.pointer}" if self.pointer else ""
        return f"{where}:{at} {self.message} [{self.rule}]" if at else f"{where}: {self.message} [{self.rule}]"

    def as_dict(self) -> dict:
        return {"source": self.source, "line": self.line, "pointer": self.pointer or None, "rule": self.rule,
                "severity": self.severity, "message": self.message}


class CatalogError(Exception):
    """Base class: a refusal with its exit code, a message and an optional hint (what to do, who does it)."""

    exit_code = EXIT_USAGE
    kind = "catalog"

    def __init__(self, message: str, *, hint: str | None = None, exit_code: int | None = None,
                 kind: str | None = None, findings: Iterable[Finding] = ()):
        super().__init__(message)
        self.message = message
        self.hint = hint
        if exit_code is not None:
            self.exit_code = exit_code
        if kind is not None:
            self.kind = kind
        self.findings = list(findings)

    def error_info(self) -> dict:
        """The ``error`` object of the ``pai.edh/v1`` envelope."""
        info = {"code": EXIT_NAMES.get(self.exit_code, "usage"), "exit": self.exit_code, "kind": self.kind,
                "message": self.message}
        if self.hint:
            info["hint"] = self.hint
        if self.findings:
            info["findings"] = [f.as_dict() for f in self.findings]
        return info


class CatalogValidationError(CatalogError):
    """Catalog sources or a lock failed validation (exit 9). ``findings`` lists every problem."""

    exit_code = EXIT_CHECKS_FAILED
    kind = "validation"

    def __init__(self, findings: Iterable[Finding], message: str | None = None):
        findings = list(findings)
        errors = [f for f in findings if f.severity == "error"]
        super().__init__(message or f"the job catalog has {len(errors)} problem(s):\n"
                         + "\n".join("  " + f.text() for f in errors), findings=findings)


class LockError(CatalogError):
    """The lock is missing, unreadable, damaged, or needs a newer CLI (exit 2)."""

    kind = "lock"


class UnknownEntry(CatalogError):
    """No catalog entry (or pipeline) with that id (exit 2, with a did-you-mean)."""

    kind = "unknown-entry"


class RunRefused(CatalogError):
    """A request was refused before any EDH call: values, rules, scopes, runtime or policy (exit 2)."""

    kind = "refused"


class NotReady(CatalogError):
    """The entry cannot run on the requested backend, or on any backend (exit 4)."""

    exit_code = EXIT_NOT_FOUND
    kind = "not-ready"


class Conflict(CatalogError):
    """Drift with ``--require-current``, or a run id that is already used (exit 8)."""

    exit_code = EXIT_CONFLICT
    kind = "conflict"
