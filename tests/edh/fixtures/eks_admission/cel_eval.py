"""A small evaluator for the CEL that the EKS front door's admission policies use (test helper).

The policies of ``edh-on-aws/modules/eks-front-door/job-shape`` run inside the Kubernetes API server. This module
evaluates the same expressions offline, so the tests can check them against EDH's Job manifests without a cluster.
It implements exactly the subset of CEL, and of the Kubernetes CEL libraries, that those policies use, with CEL's
semantics for it:

* literals: integers, strings ('...' and "..." with the usual escapes), booleans, null, lists and maps; the
  ``JSONPatch{...}`` constructor of mutating policies;
* operators ``! - + - * < <= > >= == != in && || ?:``, member selection, indexing, ``has()``;
* macros ``all exists filter map`` over lists (and the keys of maps);
* functions ``size string int dyn matches startsWith endsWith contains join``, Kubernetes ``quantity()`` with
  ``compareTo isInteger asInteger isLessThan isGreaterThan``, and ``jsonpatch.escapeKey``.

Two rules of the API server's compiler are checked when an expression is parsed (``CelCompileError``), because a
policy that breaks them is refused at apply time: a list or map literal holds values of one type (the API server's
CEL checks aggregate literals for one type; ``dyn()``, ``string()`` and ``int()`` give a value its type), and
``JSONPatch{...}`` and ``jsonpatch.*`` appear only in a mutation's JSON patch expression, not in variables.

Strictness matches CEL: selecting a missing field or key, indexing out of range, and mixing types in arithmetic or
ordering are errors; ``&&`` and ``||`` absorb an error when the other side decides the result; ``all`` and
``exists`` do the same across elements; regular expressions are unanchored searches with RE2's ``$`` (end of text
only). Anything outside the subset raises ``CelUnsupported``, so a policy change that needs more is noticed here
instead of being evaluated with the wrong meaning.

The module also applies JSON patches (RFC 6902: add, replace, remove, test) and canonicalizes Kubernetes
quantities the way the API server serializes them (``1.0`` becomes ``1``, ``1024Mi`` becomes ``1Gi``).
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Any


class CelError(Exception):
    """An evaluation error, as CEL reports one (missing key, no matching overload, ...)."""


class CelUnsupported(Exception):
    """The expression uses CEL outside the subset this evaluator implements."""


class CelCompileError(Exception):
    """The API server's compiler would refuse the expression (and with it the policy)."""


def _static_type(node) -> str | None:
    """The type the API server's checker gives a literal-shaped node; None when it depends on more than literals."""
    kind = node[0]
    if kind == "lit":
        v = node[1]
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "bool"
        return "int" if isinstance(v, int) else ("string" if isinstance(v, str) else None)
    if kind in ("list", "map"):
        values = node[1] if kind == "list" else [v for _, v in node[1]]
        inner = {_static_type(v) for v in values}
        known = inner.pop() if values and None not in inner and len(inner) == 1 else "?"
        return f"list({known})" if kind == "list" else f"map(string, {known})"
    if kind == "call" and node[2] is None and len(node[3]) == 1 and node[1] in ("dyn", "string", "int"):
        return node[1]
    return None


def _one_type(what: str, values: list) -> None:
    types = sorted({t for t in map(_static_type, values) if t is not None})
    heads = {t.split("(")[0] for t in types}
    # A list or map next to a scalar always differs; two fully known types differ when they are not equal.
    if len(heads) > 1 or (len(types) > 1 and not any("?" in t for t in types)):
        raise CelCompileError(f"a {what} literal mixes {', '.join(types)}: the API server needs one type for all its "
                              "values (convert with string() or int(), or wrap each value in dyn())")


# --------------------------------------------------------------------------------------------------- lexer

_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<int>\d+)
  | (?P<str>'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*")
  | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op>&&|\|\||==|!=|<=|>=|[-+*/%<>!?:.,\[\](){}])
""", re.X)

_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"', "`": "`", "?": "?", "a": "\a",
            "b": "\b", "f": "\f", "v": "\v"}


def _unquote(text: str) -> str:
    body, out, i = text[1:-1], [], 0
    while i < len(body):
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        nxt = body[i + 1]
        if nxt in _ESCAPES:
            out.append(_ESCAPES[nxt])
            i += 2
        elif nxt == "u":
            out.append(chr(int(body[i + 2:i + 6], 16)))
            i += 6
        elif nxt == "x":
            out.append(chr(int(body[i + 2:i + 4], 16)))
            i += 4
        else:
            raise CelUnsupported(f"string escape \\{nxt}")
    return "".join(out)


@dataclass
class _Tok:
    kind: str
    value: Any


def _tokens(src: str) -> list[_Tok]:
    out, pos = [], 0
    while pos < len(src):
        m = _TOKEN.match(src, pos)
        if not m:
            raise CelUnsupported(f"cannot read the expression at {src[pos:pos + 20]!r}")
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        text = m.group(kind)
        if kind == "int":
            out.append(_Tok("lit", int(text)))
        elif kind == "str":
            out.append(_Tok("lit", _unquote(text)))
        elif kind == "ident" and text in ("true", "false"):
            out.append(_Tok("lit", text == "true"))
        elif kind == "ident" and text == "null":
            out.append(_Tok("lit", None))
        elif kind == "ident" and text == "in":
            out.append(_Tok("op", "in"))
        else:
            out.append(_Tok(kind, text))
    out.append(_Tok("end", None))
    return out


# -------------------------------------------------------------------------------------------------- parser

_MACROS = ("all", "exists", "filter", "map")


class _Parser:
    def __init__(self, src: str, mutation: bool = False):
        self.toks, self.i = _tokens(src), 0
        self.mutation = mutation   # a mutation's JSON patch expression: JSONPatch and jsonpatch.* are declared there

    def peek(self, value=None, kind=None) -> bool:
        t = self.toks[self.i]
        return (value is None or t.value == value) and (kind is None or t.kind == kind)

    def take(self, value=None, kind=None) -> _Tok:
        """The next token; a given value is punctuation or an operator (a string literal never matches it)."""
        t = self.toks[self.i]
        if value is not None and (t.kind != "op" or t.value != value):
            raise CelUnsupported(f"expected {value!r}, found {t.value!r}")
        if kind is not None and t.kind != kind:
            raise CelUnsupported(f"expected {kind}, found {t.value!r}")
        self.i += 1
        return t

    def parse(self):
        node = self.expr()
        if not self.peek(kind="end"):
            raise CelUnsupported(f"unexpected {self.toks[self.i].value!r}")
        return node

    def expr(self):
        cond = self.binary(0)
        if self.peek("?", "op"):
            self.take("?")
            then = self.binary(0)
            self.take(":")
            other = self.expr()
            return ("cond", cond, then, other)
        return cond

    _LEVELS = [("||",), ("&&",), ("==", "!=", "<", "<=", ">", ">=", "in"), ("+", "-"), ("*", "/", "%")]

    def binary(self, level: int):
        if level == len(self._LEVELS):
            return self.unary()
        node = self.binary(level + 1)
        while self.peek(kind="op") and self.toks[self.i].value in self._LEVELS[level]:
            op = self.take().value
            node = ("bin", op, node, self.binary(level + 1))
        return node

    def unary(self):
        if self.peek("!", "op"):
            self.take()
            return ("not", self.unary())
        if self.peek("-", "op"):
            self.take()
            return ("neg", self.unary())
        return self.member()

    def args(self) -> list:
        self.take("(")
        items = []
        while not self.peek(")", "op"):
            items.append(self.expr())
            if not self.peek(")", "op"):
                self.take(",")
        self.take(")")
        return items

    def member(self):
        node = self.primary()
        while True:
            if self.peek(".", "op"):
                self.take()
                name = self.take(kind="ident").value
                if self.peek("(", "op"):
                    if name in _MACROS:
                        self.take("(")
                        var = self.take(kind="ident").value
                        self.take(",")
                        body = self.expr()
                        self.take(")")
                        node = ("macro", name, node, var, body)
                    else:
                        node = ("call", name, node, self.args())
                else:
                    node = ("select", node, name)
            elif self.peek("[", "op"):
                self.take()
                index = self.expr()
                self.take("]")
                node = ("index", node, index)
            else:
                return node

    def primary(self):
        t = self.toks[self.i]
        if t.kind == "lit":
            self.i += 1
            return ("lit", t.value)
        if t.value == "(":
            self.take()
            node = self.expr()
            self.take(")")
            return node
        if t.value == "[":
            self.take()
            items = []
            while not self.peek("]", "op"):
                items.append(self.expr())
                if not self.peek("]", "op"):
                    self.take(",")
            self.take("]")
            _one_type("list", items)
            return ("list", items)
        if t.value == "{":
            self.take()
            entries = []
            while not self.peek("}", "op"):
                key = self.expr()
                self.take(":")
                entries.append((key, self.expr()))
                if not self.peek("}", "op"):
                    self.take(",")
            self.take("}")
            _one_type("map", [v for _, v in entries])
            return ("map", entries)
        if t.kind == "ident":
            self.i += 1
            name = t.value
            if name == "has" and self.peek("(", "op"):
                self.take()
                arg = self.expr()
                self.take(")")
                if arg[0] != "select":
                    raise CelUnsupported("has() needs a field selection")
                return ("has", arg[1], arg[2])
            if name in ("JSONPatch", "jsonpatch") and not self.mutation:
                raise CelCompileError(f"{name} is declared only in a mutation's JSON patch expression, not in variables")
            if name == "JSONPatch" and self.peek("{", "op"):
                self.take()
                fields = []
                while not self.peek("}", "op"):
                    field = self.take(kind="ident").value
                    self.take(":")
                    fields.append((field, self.expr()))
                    if not self.peek("}", "op"):
                        self.take(",")
                self.take("}")
                return ("jsonpatch", fields)
            if self.peek("(", "op"):
                return ("call", name, None, self.args())
            return ("ident", name)
        raise CelUnsupported(f"unexpected {t.value!r}")


# --------------------------------------------------------------------------------------------- quantities

_SUFFIX = {"": Fraction(1), "n": Fraction(1, 10**9), "u": Fraction(1, 10**6), "m": Fraction(1, 1000),
           "k": Fraction(1000), "M": Fraction(10**6), "G": Fraction(10**9), "T": Fraction(10**12),
           "P": Fraction(10**15), "E": Fraction(10**18),
           "Ki": Fraction(2**10), "Mi": Fraction(2**20), "Gi": Fraction(2**30), "Ti": Fraction(2**40),
           "Pi": Fraction(2**50), "Ei": Fraction(2**60)}
_QUANTITY = re.compile(r"^([+-]?)(\d+(?:\.\d*)?|\.\d+)(Ki|Mi|Gi|Ti|Pi|Ei|[numkMGTPE]?)$")


@dataclass(frozen=True)
class Quantity:
    """A Kubernetes resource quantity: an exact value and the suffix family it was written in."""

    value: Fraction
    binary: bool

    @classmethod
    def parse(cls, text: str) -> "Quantity":
        if not isinstance(text, str):
            raise CelError(f"quantity() needs a string, not {type(text).__name__}")
        m = _QUANTITY.match(text)
        if not m:
            raise CelError(f"invalid quantity {text!r}")
        sign = -1 if m.group(1) == "-" else 1
        value = sign * Fraction(m.group(2)) * _SUFFIX[m.group(3)]
        return cls(value, m.group(3).endswith("i"))

    def canonical(self) -> str:
        """The string the API server stores for this quantity."""
        v = self.value
        if v == 0:
            return "0"
        if self.binary and v.denominator == 1 and abs(v) >= 1024:
            for suffix, exp in (("Ei", 60), ("Pi", 50), ("Ti", 40), ("Gi", 30), ("Mi", 20), ("Ki", 10)):
                if v.numerator % (2**exp) == 0:
                    return f"{v.numerator // 2**exp}{suffix}"
        for suffix, exp in (("E", 18), ("P", 15), ("T", 12), ("G", 9), ("M", 6), ("k", 3), ("", 0), ("m", -3),
                            ("u", -6), ("n", -9)):
            scaled = v / Fraction(10) ** exp
            if scaled.denominator == 1:
                return f"{scaled.numerator}{suffix}"
        raise CelUnsupported(f"quantity below nano precision: {v}")


def canonical_quantity(text: Any) -> Any:
    """The API server's serialization of a quantity value (strings and integers); other values unchanged."""
    if isinstance(text, bool) or not isinstance(text, (str, int)):
        return text
    return Quantity.parse(str(text)).canonical()


# ------------------------------------------------------------------------------------------------- values

def _type(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "map"
    if isinstance(v, Quantity):
        return "quantity"
    raise CelUnsupported(f"value of type {type(v).__name__}")


def cel_equal(a: Any, b: Any) -> bool:
    ta, tb = _type(a), _type(b)
    if ta != tb:
        return False  # heterogeneous equality is false in CEL
    if ta == "list":
        return len(a) == len(b) and all(cel_equal(x, y) for x, y in zip(a, b))
    if ta == "map":
        return a.keys() == b.keys() and all(cel_equal(a[k], b[k]) for k in a)
    return a == b


def _regex(pattern: str) -> re.Pattern:
    # RE2 (CEL's engine) matches "$" only at the end of the text; Python's "$" also matches before a final newline.
    if pattern.endswith("$") and not pattern.endswith("\\$"):
        pattern = pattern[:-1] + r"\Z"
    return re.compile(pattern)


class _Lazy:
    """The ``variables`` object: each variable is compiled once and evaluated on first use."""

    def __init__(self, evaluator: "Evaluator", definitions: list[dict]):
        self._ev, self._defs, self._values = evaluator, {}, {}
        for d in definitions:
            self._defs[d["name"]] = _Parser(d["expression"]).parse()

    def get(self, name: str) -> Any:
        if name not in self._defs:
            raise CelError(f"undeclared variable {name}")
        if name not in self._values:
            # A variable sees only object, request and the other variables, wherever it is first used.
            saved, self._ev.scope = self._ev.scope, self._ev.scope[:1]
            try:
                self._values[name] = ("ok", self._ev.eval(self._defs[name]))
            except CelError as err:
                self._values[name] = ("error", err)
            finally:
                self._ev.scope = saved
        kind, value = self._values[name]
        if kind == "error":
            raise value
        return value


class Evaluator:
    """Evaluates expressions for one admission request: ``object``, ``request`` and the policy's variables."""

    def __init__(self, obj: dict, request: dict, variables: list[dict] | None = None):
        self.scope = [{"object": obj, "request": request}]
        self.variables = _Lazy(self, variables or [])

    # -- entry points

    def evaluate(self, expression: str, mutation: bool = False) -> Any:
        return self.eval(_Parser(expression, mutation).parse())

    # -- the tree walk

    def lookup(self, name: str) -> Any:
        for frame in reversed(self.scope):
            if name in frame:
                return frame[name]
        raise CelError(f"undeclared reference {name}")

    def eval(self, node) -> Any:
        kind = node[0]
        if kind == "lit":
            return node[1]
        if kind == "ident":
            if node[1] == "variables":
                return self.variables
            return self.lookup(node[1])
        if kind == "list":
            return [self.eval(n) for n in node[1]]
        if kind == "map":
            out = {}
            for k, v in node[1]:
                key = self.eval(k)
                if _type(key) not in ("string", "int", "bool"):
                    raise CelError("map keys must be strings, integers or booleans")
                if key in out:
                    raise CelError(f"duplicate map key {key!r}")
                out[key] = self.eval(v)
            return out
        if kind == "jsonpatch":
            patch = {}
            for field, expr in node[1]:
                if field not in ("op", "path", "from", "value"):
                    raise CelError(f"JSONPatch has no field {field}")
                patch[field] = self.eval(expr)
            return patch
        if kind == "select":
            if node[1] == ("ident", "variables"):
                return self.variables.get(node[2])
            return self._select(self.eval(node[1]), node[2])
        if kind == "has":
            target = self.eval(node[1]) if node[1] != ("ident", "variables") else None
            if isinstance(target, dict):
                return node[2] in target
            raise CelError("has() on a value that is not a map or object")
        if kind == "index":
            return self._index(self.eval(node[1]), self.eval(node[2]))
        if kind == "not":
            v = self.eval(node[1])
            if not isinstance(v, bool):
                raise CelError("no matching overload for '!'")
            return not v
        if kind == "neg":
            v = self.eval(node[1])
            if _type(v) != "int":
                raise CelError("no matching overload for '-'")
            return -v
        if kind == "cond":
            c = self.eval(node[1])
            if not isinstance(c, bool):
                raise CelError("condition is not a boolean")
            return self.eval(node[2] if c else node[3])
        if kind == "bin":
            return self._binary(node[1], node[2], node[3])
        if kind == "macro":
            return self._macro(node[1], self.eval(node[2]), node[3], node[4])
        if kind == "call":
            return self._call(node[1], node[2], node[3])
        raise CelUnsupported(kind)

    def _select(self, target: Any, field: str) -> Any:
        if isinstance(target, dict):
            if field not in target:
                raise CelError(f"no such key: {field}")
            return target[field]
        raise CelError(f"cannot select {field} from {_type(target)}")

    def _index(self, target: Any, index: Any) -> Any:
        if isinstance(target, list):
            if _type(index) != "int" or not 0 <= index < len(target):
                raise CelError(f"index out of range: {index!r}")
            return target[index]
        if isinstance(target, dict):
            if _type(index) not in ("string", "int", "bool") or index not in target:
                raise CelError(f"no such key: {index!r}")
            return target[index]
        raise CelError(f"cannot index {_type(target)}")

    def _binary(self, op: str, left, right) -> Any:
        if op in ("&&", "||"):
            decisive = op == "||"  # the value of one side that decides the result
            first_error = None
            for side in (left, right):
                try:
                    v = self.eval(side)
                except CelError as err:
                    first_error = first_error or err
                    continue
                if not isinstance(v, bool):
                    raise CelError(f"no matching overload for '{op}'")
                if v is decisive:
                    return decisive
            if first_error:
                raise first_error
            return not decisive
        a, b = self.eval(left), self.eval(right)
        ta, tb = _type(a), _type(b)
        if op == "==":
            return cel_equal(a, b)
        if op == "!=":
            return not cel_equal(a, b)
        if op == "in":
            if tb == "list":
                return any(cel_equal(a, x) for x in b)
            if tb == "map":
                return ta in ("string", "int", "bool") and a in b
            raise CelError("no matching overload for 'in'")
        if op == "+":
            if ta == tb and ta in ("int", "string", "list"):
                return a + b
            raise CelError(f"no matching overload for '+' on {ta} and {tb}")
        if op in ("-", "*", "/", "%"):
            if ta == tb == "int":
                if op == "-":
                    return a - b
                if op == "*":
                    return a * b
                if b == 0:
                    raise CelError("division by zero")
                q = abs(a) // abs(b) * (1 if (a >= 0) == (b >= 0) else -1)
                return q if op == "/" else a - q * b
            raise CelError(f"no matching overload for '{op}' on {ta} and {tb}")
        if op in ("<", "<=", ">", ">="):
            if ta == tb and ta in ("int", "string"):
                return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]
            raise CelError(f"no matching overload for '{op}' on {ta} and {tb}")
        raise CelUnsupported(op)

    def _macro(self, name: str, target: Any, var: str, body) -> Any:
        if isinstance(target, dict):
            items = list(target.keys())
        elif isinstance(target, list):
            items = target
        else:
            raise CelError(f"{name}() on {_type(target)}")
        results, first_error = [], None
        for item in items:
            self.scope.append({var: item})
            try:
                try:
                    v = self.eval(body)
                except CelError as err:
                    if name in ("filter", "map"):
                        raise
                    first_error = first_error or err
                    continue
            finally:
                self.scope.pop()
            if name == "map":
                results.append(v)
                continue
            if not isinstance(v, bool):
                raise CelError(f"{name}() predicate is not a boolean")
            if name == "all" and v is False:
                return False
            if name == "exists" and v is True:
                return True
            if name == "filter" and v:
                results.append(item)
        if name in ("all", "exists"):
            if first_error:
                raise first_error
            return name == "all"
        return results

    def _call(self, name: str, target, args: list) -> Any:
        if target == ("ident", "jsonpatch"):
            if name != "escapeKey" or len(args) != 1:
                raise CelUnsupported(f"jsonpatch.{name}")
            key = self.eval(args[0])
            if _type(key) != "string":
                raise CelError("jsonpatch.escapeKey() needs a string")
            return key.replace("~", "~0").replace("/", "~1")
        values = [self.eval(a) for a in args]
        if target is None:
            return self._function(name, values)
        return self._method(name, self.eval(target), values)

    def _function(self, name: str, values: list) -> Any:
        if name == "size" and len(values) == 1:
            return self._method("size", values[0], [])
        if name == "dyn" and len(values) == 1:
            return values[0]   # only the compiler's view of the type changes
        if name == "string" and len(values) == 1:
            v = values[0]
            t = _type(v)
            if t == "string":
                return v
            if t == "int":
                return str(v)
            if t == "bool":
                return "true" if v else "false"
            raise CelError(f"no matching overload for string({t})")
        if name == "int" and len(values) == 1:
            v = values[0]
            t = _type(v)
            if t == "int":
                return v
            if t == "string" and re.fullmatch(r"[+-]?\d+", v):
                return int(v)
            raise CelError(f"cannot convert {v!r} to int")
        if name == "quantity" and len(values) == 1:
            return Quantity.parse(values[0])
        raise CelUnsupported(f"function {name}/{len(values)}")

    def _method(self, name: str, target: Any, values: list) -> Any:
        t = _type(target)
        if name == "size" and not values:
            if t in ("string", "list", "map"):
                return len(target)
            raise CelError(f"size() of {t}")
        if t == "string" and len(values) == 1 and _type(values[0]) == "string":
            if name == "matches":
                return _regex(values[0]).search(target) is not None
            if name == "startsWith":
                return target.startswith(values[0])
            if name == "endsWith":
                return target.endswith(values[0])
            if name == "contains":
                return values[0] in target
        if t == "list" and name == "join" and len(values) <= 1:
            sep = values[0] if values else ""
            if _type(sep) != "string" or any(_type(x) != "string" for x in target):
                raise CelError("join() needs a list of strings and a string separator")
            return sep.join(target)
        if t == "quantity":
            if name == "compareTo" and len(values) == 1 and _type(values[0]) == "quantity":
                return (target.value > values[0].value) - (target.value < values[0].value)
            if name == "isLessThan" and len(values) == 1 and _type(values[0]) == "quantity":
                return target.value < values[0].value
            if name == "isGreaterThan" and len(values) == 1 and _type(values[0]) == "quantity":
                return target.value > values[0].value
            if name == "isInteger" and not values:
                return target.value.denominator == 1
            if name == "asInteger" and not values:
                if target.value.denominator != 1:
                    raise CelError("quantity is not an integer")
                return target.value.numerator
        raise CelUnsupported(f"method {t}.{name}/{len(values)}")


# ---------------------------------------------------------------------------------------------- JSON patch

def _pointer(path: str) -> list[str]:
    if path == "":
        return []
    if not path.startswith("/"):
        raise CelError(f"invalid JSON pointer {path!r}")
    return [p.replace("~1", "/").replace("~0", "~") for p in path[1:].split("/")]


def apply_json_patch(document: Any, patches: list[dict]) -> Any:
    """Apply RFC 6902 operations (add, replace, remove, test) to a copy of document."""
    doc = copy.deepcopy(document)
    for patch in patches:
        op, parts = patch.get("op"), _pointer(patch.get("path", ""))
        if not parts:
            raise CelUnsupported("a patch of the whole document")
        parent = doc
        for p in parts[:-1]:
            if isinstance(parent, list):
                parent = parent[int(p)]
            elif isinstance(parent, dict) and p in parent:
                parent = parent[p]
            else:
                raise CelError(f"patch path {patch['path']} does not exist")
        last = parts[-1]
        value = copy.deepcopy(patch.get("value"))
        if op == "add":
            if isinstance(parent, list):
                if last == "-":
                    parent.append(value)
                else:
                    parent.insert(int(last), value)
            else:
                parent[last] = value
        elif op == "replace":
            if isinstance(parent, list):
                parent[int(last)] = value
            elif last in parent:
                parent[last] = value
            else:
                raise CelError(f"replace of missing {patch['path']}")
        elif op == "remove":
            if isinstance(parent, list):
                del parent[int(last)]
            elif last in parent:
                del parent[last]
            else:
                raise CelError(f"remove of missing {patch['path']}")
        elif op == "test":
            current = parent[int(last)] if isinstance(parent, list) else parent.get(last)
            if not cel_equal(current, value):
                raise CelError(f"test failed at {patch['path']}")
        else:
            raise CelUnsupported(f"JSON patch op {op}")
    return doc
