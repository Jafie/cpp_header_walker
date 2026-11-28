"""Minimal C/C++ preprocessor: directives, macros and ``#if`` evaluation.

It only does what include analysis needs: decide which ``#include``
directives are active for a given set of defines. No text is produced.

Supported:

* ``#if``, ``#ifdef``, ``#ifndef``, ``#elif``, ``#elifdef``, ``#elifndef``,
  ``#else``, ``#endif``, ``#define`` / ``#undef`` (object-like and function-like
  macros, including variadic, ``#`` and ``##``), ``#pragma once``.
* Full ``#if`` expression grammar (C operator precedence, ternary, char and
  integer literals with suffixes/digit separators), ``defined``,
  ``__has_include``, ``true`` / ``false``.
* Computed includes: ``#include MACRO``.

There are two evaluation policies:

**strict** (``strict=True``): compiler semantics. An identifier that is not a
macro evaluates to ``0``, and ``defined(X)`` is false for an unknown ``X``.
Use it when the macro state is complete, i.e. when a translation unit is
walked from its root.

**conservative** (``strict=False``): use it when a file is analysed out of
context, as in the project index. The including files may define macros the
analysis cannot see, so an unknown macro is *unknown*. A condition that
depends on one keeps all of its branches, so no include is hidden because of
a macro defined elsewhere.

Unknown values are represented as ``None`` (three-valued logic).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Callable, Iterable, Iterator, Optional

from .security import MAX_MACRO_TOKENS

# --------------------------------------------------------------------------- directives


@dataclass(frozen=True)
class Include:
    """One ``#include`` directive."""

    name: str       #: text between the delimiters, e.g. ``foo/bar.h``
    angled: bool    #: ``True`` for ``<...>``, ``False`` for ``"..."``
    line: int       #: 1-based line number

    def spelling(self) -> str:
        return f"<{self.name}>" if self.angled else f'"{self.name}"'


@dataclass(frozen=True)
class Directive:
    """A preprocessor directive relevant to include analysis."""

    kind: str   #: include, define, undef, if, ifdef, ifndef, elif, elifdef, elifndef, else, endif, pragma_once
    arg: str    #: text after the directive name
    line: int   #: 1-based line number
    include: Optional[Include] = None  #: literal include target (``None`` for computed includes)


@dataclass(frozen=True)
class FileDirectives:
    """Directives of one file, plus its include guard if it has a classic one."""

    directives: tuple[Directive, ...] = ()
    guard: Optional[str] = None

    @property
    def includes(self) -> list[Include]:
        """Every literal include, whatever the conditions around it."""
        return [d.include for d in self.directives if d.include]


_INCLUDE_KINDS = {"include", "include_next", "import"}
_KEPT_KINDS = {"define", "undef", "if", "ifdef", "ifndef", "elif", "elifdef", "elifndef", "else", "endif"}
_CONDITIONAL_OPEN = {"if", "ifdef", "ifndef"}

# String/char literals (kept) and comments (removed) in one pass, so "//" in a
# string is not taken for a comment.
_STRIP_RE = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|//[^\n]*|/\*.*?(?:\*/|\Z)', re.S)
_DIRECTIVE_RE = re.compile(r"[ \t]*#[ \t]*([A-Za-z_]\w*)(.*)", re.S)
_LITERAL_INCLUDE_RE = re.compile(r'\s*(?:"([^"\n]+)"|<([^>\n]+)>)')
_IDENT_RE = re.compile(r"\s*([A-Za-z_]\w*)")
_NOT_DEFINED_RE = re.compile(r"!\s*defined\s*(?:\(\s*([A-Za-z_]\w*)\s*\)|([A-Za-z_]\w*))\s*")


def _strip_comment(match: re.Match) -> str:
    text = match.group(0)
    if text[0] in "\"'":
        return text
    return " " + "\n" * text.count("\n")  # keep line numbers stable


def _first_ident(text: str) -> Optional[str]:
    m = _IDENT_RE.match(text)
    return m.group(1) if m else None


def parse_directives(text: str) -> FileDirectives:
    """Extract the relevant directives of a source text (comments ignored)."""
    lines = _STRIP_RE.sub(_strip_comment, text).split("\n")
    out: list[Directive] = []
    i = 0
    while i < len(lines):
        line = lines[i].rstrip("\r")
        start = i + 1
        i += 1
        if not line.lstrip().startswith("#"):
            continue
        if line.endswith("\\"):  # continuation lines (joined once: linear time)
            parts = [line[:-1]]
            while i < len(lines):
                part = lines[i].rstrip("\r")
                i += 1
                if not part.endswith("\\"):
                    parts.append(part)
                    break
                parts.append(part[:-1])
            line = "".join(parts)
        m = _DIRECTIVE_RE.match(line)
        if not m:
            continue
        name, arg = m.group(1), m.group(2).strip()
        if name in _INCLUDE_KINDS:
            lit = _LITERAL_INCLUDE_RE.match(arg)
            inc = None
            if lit:
                quoted, angled = lit.group(1), lit.group(2)
                inc = Include((quoted if quoted is not None else angled).strip(), quoted is None, start)
            out.append(Directive("include", arg, start, inc))
        elif name in _KEPT_KINDS:
            out.append(Directive(name, arg, start))
        elif name == "pragma" and arg.split()[:1] == ["once"]:
            out.append(Directive("pragma_once", "", start))
    directives = tuple(out)
    return FileDirectives(directives, _detect_guard(directives))


def parse_includes(text: str) -> list[Include]:
    """Every literal ``#include`` of a source text, conditions ignored."""
    return parse_directives(text).includes


def _detect_guard(ds: tuple[Directive, ...]) -> Optional[str]:
    """Name of the include guard if the file is ``#ifndef G / #define G ... #endif``."""
    if len(ds) < 3 or ds[1].kind != "define":
        return None
    if ds[0].kind == "ifndef":
        name = _first_ident(ds[0].arg)
    elif ds[0].kind == "if":
        m = _NOT_DEFINED_RE.fullmatch(ds[0].arg)
        name = (m.group(1) or m.group(2)) if m else None
    else:
        return None
    if not name or _first_ident(ds[1].arg) != name:
        return None
    depth = 0
    for k, d in enumerate(ds):
        if d.kind in _CONDITIONAL_OPEN:
            depth += 1
        elif d.kind == "endif":
            depth -= 1
            if depth == 0:
                return name if k == len(ds) - 1 else None
    return None


# --------------------------------------------------------------------------- tokens & macros

_TOKEN_RE = re.compile(r"""
    (?P<ws>\s+)
  | (?P<chr>(?:u8|[uUL])?'(?:\\.|[^'\\])*(?:'|\Z))
  | (?P<str>(?:u8|[uUL])?"(?:\\.|[^"\\])*(?:"|\Z))
  | (?P<num>\.?\d(?:[eEpP][+-]|[\w.']|)*)
  | (?P<id>[A-Za-z_]\w*)
  | (?P<op>\#\#|<<=|>>=|\|\||&&|==|!=|<=|>=|<<|>>|->|\+\+|--|[-+*/%<>!~&|^?:(),\#\[\]{};.=])
  | (?P<other>.)
""", re.X | re.S)

#: Token produced when a macro of unknown definition is expanded.
UNKNOWN_TOKEN = "\x00unknown"
_HAS_INCLUDE = {"__has_include", "__has_include_next"}


@lru_cache(maxsize=65536)
def tokenize(text: str) -> tuple[str, ...]:
    """Split preprocessor text into tokens (whitespace dropped)."""
    return tuple(m.group(0) for m in _TOKEN_RE.finditer(text) if m.lastgroup != "ws")


def _is_ident(token: str) -> bool:
    return token[:1].isalpha() or token[:1] == "_"


@dataclass(frozen=True)
class Macro:
    """A macro definition. ``params`` is ``None`` for object-like macros."""

    params: Optional[tuple[str, ...]] = None
    body: tuple[str, ...] = ()
    variadic: bool = False


#: The macro may or may not be defined (defined in a branch of unknown state).
UNKNOWN_MACRO = Macro(body=(UNKNOWN_TOKEN,))
#: The macro is known *not* to be defined (``#undef`` seen).
UNDEFINED = Macro()

MacroTable = dict  # name -> Macro (including the UNKNOWN_MACRO / UNDEFINED sentinels)


def parse_define(arg: str) -> Optional[tuple[str, Macro]]:
    """Parse the text after ``#define``; ``None`` if malformed."""
    m = _IDENT_RE.match(arg)
    if not m:
        return None
    name, rest = m.group(1), arg[m.end():]
    if not rest.startswith("("):  # a space before "(" makes an object-like macro
        return name, Macro(None, tokenize(rest))
    close = rest.find(")")
    if close < 0:
        return None
    params = [p.strip() for p in rest[1:close].split(",") if p.strip()]
    variadic = bool(params) and params[-1].endswith("...")
    if variadic:
        params[-1] = params[-1][:-3].strip() or "__VA_ARGS__"
    return name, Macro(tuple(params), tokenize(rest[close + 1:]), variadic)


_USER_DEFINE_RE = re.compile(r"[A-Za-z_]\w*(\([^()]*\))?(=.*)?", re.S)


def normalize_define(text: str) -> str:
    """Validate and normalize a user define: ``NAME``, ``NAME=VALUE`` or ``F(x)=VALUE``.

    A leading ``-D`` or ``/D`` is accepted and removed.

    :raises ValueError: if the text is not a valid define.
    """
    text = text.strip()
    if text[:2] in ("-D", "/D"):
        text = text[2:].strip()
    if not _USER_DEFINE_RE.fullmatch(text):
        raise ValueError(f"Invalid define: {text!r} (expected NAME, NAME=VALUE or NAME(args)=VALUE)")
    return text


def define_name(text: str) -> str:
    """Macro name of a user define entry (``A=1`` -> ``A``)."""
    return re.match(r"\s*([A-Za-z_]\w*)", text).group(1) if re.match(r"\s*[A-Za-z_]", text) else text


def parse_user_define(text: str) -> tuple[str, Macro]:
    """Parse a user define like the compiler's ``-D``: ``NAME`` means ``NAME=1``."""
    text = normalize_define(text)
    head, sep, value = text.partition("=")
    parsed = parse_define(f"{head} {value if sep else '1'}")
    if parsed is None:
        raise ValueError(f"Invalid define: {text!r}")
    return parsed


def build_macro_table(defines: Iterable[str]) -> MacroTable:
    """Macro table for a list of user defines (later definitions win)."""
    table: MacroTable = {}
    for d in defines:
        name, macro = parse_user_define(d)
        table[name] = macro
    return table


def _lookup(macros: MacroTable, name: str) -> Optional[Macro]:
    macro = macros.get(name)
    return None if macro is UNDEFINED else macro


def _paren_group(tokens: tuple[str, ...] | list[str], start: int) -> tuple[list[str], int]:
    """Tokens inside the parenthesis opening at ``start``; returns (inner, index after ``)``)."""
    if start >= len(tokens) or tokens[start] != "(":
        raise _EvalError("expected (")
    depth = 0
    for j in range(start, len(tokens)):
        if tokens[j] == "(":
            depth += 1
        elif tokens[j] == ")":
            depth -= 1
            if depth == 0:
                return list(tokens[start + 1:j]), j + 1
    raise _EvalError("unbalanced parenthesis")


def _split_args(inner: list[str]) -> list[list[str]]:
    args: list[list[str]] = [[]]
    depth = 0
    for t in inner:
        if t == "," and depth == 0:
            args.append([])
            continue
        depth += (t == "(") - (t == ")")
        args[-1].append(t)
    return args


class _Budget:
    """Tokens an expansion may still produce (shared by the recursive calls)."""

    def __init__(self, tokens: int = MAX_MACRO_TOKENS) -> None:
        self.left = tokens

    def spend(self, count: int) -> None:
        self.left -= count
        if self.left < 0:
            raise _EvalError("macro expansion too large")


def expand(tokens: Iterable[str], macros: MacroTable, hide: frozenset = frozenset(), depth: int = 0,
           budget: Optional[_Budget] = None) -> list[str]:
    """Macro-expand a token sequence.

    The operands of ``defined`` and ``__has_include`` are copied verbatim. A
    macro of unknown definition expands to :data:`UNKNOWN_TOKEN`.

    :raises _EvalError: when the expansion exceeds :data:`MAX_MACRO_TOKENS`
        (a "macro bomb"); callers treat the result as unknown.
    """
    budget = budget or _Budget()
    tokens = list(tokens)
    budget.spend(len(tokens))
    out: list[str] = []
    i, n = 0, len(tokens)
    while i < n:
        t = tokens[i]
        if t == "defined":
            end = i + 4 if i + 1 < n and tokens[i + 1] == "(" else i + 2
            out.extend(tokens[i:end])
            i = end
            continue
        if t in _HAS_INCLUDE:
            try:
                _, end = _paren_group(tokens, i + 1)
            except _EvalError:
                end = i + 1
            out.extend(tokens[i:end])
            i = end
            continue
        macro = _lookup(macros, t) if _is_ident(t) and t not in hide and depth < 200 else None
        if macro is None:
            out.append(t)
            i += 1
        elif macro.params is None:
            out.extend(expand(macro.body, macros, hide | {t}, depth + 1, budget))
            i += 1
        elif i + 1 < n and tokens[i + 1] == "(":
            try:
                inner, end = _paren_group(tokens, i + 1)
            except _EvalError:
                out.append(t)
                i += 1
                continue
            body = _substitute(macro, _split_args(inner), macros, hide, depth, budget)
            out.extend(expand(body, macros, hide | {t}, depth + 1, budget))
            i = end
        else:
            out.append(t)
            i += 1
    return out


def _stringize(tokens: list[str]) -> str:
    return '"' + " ".join(tokens).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _substitute(macro: Macro, args: list[list[str]], macros: MacroTable, hide: frozenset, depth: int,
                budget: _Budget) -> list[str]:
    params = macro.params or ()
    if not params and args == [[]]:
        args = []
    if macro.variadic:
        fixed = len(params) - 1
        rest = args[fixed:]
        merged: list[str] = []
        for k, a in enumerate(rest):
            merged.extend(([","] if k else []) + a)
        args = args[:fixed] + [merged]
    args = args + [[] for _ in range(len(params) - len(args))]
    mapping = dict(zip(params, args))

    body, out = macro.body, []
    i = 0
    while i < len(body):
        t = body[i]
        if t == "#" and i + 1 < len(body) and body[i + 1] in mapping:
            out.append(_stringize(mapping[body[i + 1]]))
            i += 2
            continue
        if t in mapping:
            pasted = (i > 0 and body[i - 1] == "##") or (i + 1 < len(body) and body[i + 1] == "##")
            out.extend(mapping[t] if pasted else expand(mapping[t], macros, hide, depth + 1, budget))
            budget.spend(len(mapping[t]))
        else:
            out.append(t)
        i += 1
    if "##" not in out:
        return out
    result: list[str] = []
    i = 0
    while i < len(out):
        if out[i] == "##" and result and i + 1 < len(out):
            result.extend(tokenize(result.pop() + out[i + 1]))
            i += 2
        elif out[i] == "##":
            i += 1
        else:
            result.append(out[i])
            i += 1
    return result


# --------------------------------------------------------------------------- #if evaluation

class _EvalError(Exception):
    pass


Tri = Optional[bool]  # True / False / None (unknown)


def _not3(a: Tri) -> Tri:
    return None if a is None else not a


def _and3(a: Tri, b: Tri) -> Tri:
    if a is False or b is False:
        return False
    return None if a is None or b is None else True


def _or3(a: Tri, b: Tri) -> Tri:
    if a is True or b is True:
        return True
    return None if a is None or b is None else False


def is_defined(macros: MacroTable, name: str, strict: bool = True) -> Tri:
    """``defined(name)``: ``None`` when unknown (conservative mode only)."""
    if name in _HAS_INCLUDE:
        return True
    macro = macros.get(name)
    if macro is None:
        return False if strict else None
    if macro is UNDEFINED:
        return False
    return None if macro is UNKNOWN_MACRO else True


_NUMBER_RE = re.compile(r"(0[xX][0-9a-fA-F]+|0[bB][01]+|\d+)[uUlLzZ]*")
_ESCAPES = {"n": 10, "t": 9, "r": 13, "0": 0, "\\": 92, "'": 39, '"': 34, "a": 7, "b": 8, "f": 12, "v": 11, "?": 63}


def _number(token: str) -> Optional[int]:
    m = _NUMBER_RE.fullmatch(token.replace("'", ""))
    if not m:
        return None  # floating point: not allowed in #if
    body = m.group(1)
    if body[:2].lower() in ("0x", "0b"):
        return int(body, 0)
    try:
        return int(body, 8) if len(body) > 1 and body[0] == "0" else int(body)
    except ValueError:
        return None


def _char(token: str) -> int:
    body = token[token.index("'") + 1:-1]
    if not body.startswith("\\"):
        return ord(body[0]) if body else 0
    esc = body[1:]
    if esc[:1] in ("x", "X"):
        return int(esc[1:] or "0", 16)
    if esc[:1].isdigit():
        return int(esc, 8)
    return _ESCAPES.get(esc[:1], ord(esc[:1] or "\0"))


def _header_name(tokens: list[str], macros: MacroTable, line: int = 0) -> Optional[Include]:
    """``"x.h"`` or ``< x / y . h >`` token sequence -> Include (macros expanded if needed)."""
    if tokens and _is_ident(tokens[0]):
        tokens = expand(tokens, macros)
    if not tokens:
        return None
    first = tokens[0]
    if len(first) >= 2 and first[0] == '"' and first[-1] == '"':
        return Include(first[1:-1], False, line)
    if first == "<" and ">" in tokens:
        return Include("".join(tokens[1:tokens.index(">")]), True, line)
    return None


def _to_values(tokens: list[str], macros: MacroTable, strict: bool,
               has_include: Optional[Callable[[Include], bool]]) -> list:
    """Replace operands by values (``int`` or ``None`` = unknown); operators stay ``str``."""
    unknown_ident = 0 if strict else None
    out: list = []
    i, n = 0, len(tokens)
    while i < n:
        t = tokens[i]
        if t == "defined":
            if i + 3 < n and tokens[i + 1] == "(" and tokens[i + 3] == ")":
                name, i = tokens[i + 2], i + 4
            elif i + 1 < n and _is_ident(tokens[i + 1]):
                name, i = tokens[i + 1], i + 2
            else:
                raise _EvalError("bad defined")
            v = is_defined(macros, name, strict)
            out.append(None if v is None else int(v))
        elif t in _HAS_INCLUDE:
            inner, i = _paren_group(tokens, i + 1)
            inc = _header_name(inner, macros)
            if inc is None:
                raise _EvalError("bad __has_include")
            out.append(None if has_include is None else int(has_include(inc)))
        elif t == UNKNOWN_TOKEN:
            out.append(None)
            i += 1
        elif _is_ident(t):
            if i + 1 < n and tokens[i + 1] == "(":
                # function-like macro not defined, or compiler builtin (__has_builtin, ...)
                _, i = _paren_group(tokens, i + 1)
                out.append(unknown_ident)
                continue
            if t in ("true", "false"):
                out.append(int(t == "true"))
            else:
                out.append(0 if macros.get(t) is UNDEFINED else unknown_ident)
            i += 1
        elif t[0].isdigit() or (t[0] == "." and t[1:2].isdigit()):
            out.append(_number(t))
            i += 1
        elif t.endswith("'"):
            out.append(_char(t))
            i += 1
        elif t.endswith('"'):
            raise _EvalError("string in #if")
        else:
            out.append(t)
            i += 1
    return out


_BINARY_LEVELS = [("||",), ("&&",), ("|",), ("^",), ("&",), ("==", "!="), ("<", ">", "<=", ">="),
                  ("<<", ">>"), ("+", "-"), ("*", "/", "%")]
_END = "\x00end"


def _trunc_div(a: int, b: int) -> int:
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def _apply(op: str, a: Optional[int], b: Optional[int]) -> Optional[int]:
    if op == "||":
        if a or b:
            return 1
        return None if a is None or b is None else 0
    if op == "&&":
        if a == 0 or b == 0:
            return 0
        return None if a is None or b is None else 1
    if a is None or b is None:
        return None
    if op in ("/", "%"):
        if b == 0:
            return None
        q = _trunc_div(a, b)
        return q if op == "/" else a - b * q
    if op in ("<<", ">>"):
        if not 0 <= b < 64:
            return None
        return a << b if op == "<<" else a >> b
    return {
        "|": lambda: a | b, "^": lambda: a ^ b, "&": lambda: a & b,
        "==": lambda: int(a == b), "!=": lambda: int(a != b),
        "<": lambda: int(a < b), ">": lambda: int(a > b), "<=": lambda: int(a <= b), ">=": lambda: int(a >= b),
        "+": lambda: a + b, "-": lambda: a - b, "*": lambda: a * b,
    }[op]()


class _Parser:
    """Recursive-descent parser/evaluator over a value/operator list."""

    def __init__(self, items: list) -> None:
        self.items, self.pos = items, 0

    def peek(self):
        return self.items[self.pos] if self.pos < len(self.items) else _END

    def expect(self, op: str) -> None:
        if self.peek() != op:
            raise _EvalError(f"expected {op}")
        self.pos += 1

    def expression(self) -> Optional[int]:
        value = self.conditional()
        while self.peek() == ",":
            self.pos += 1
            value = self.conditional()
        return value

    def conditional(self) -> Optional[int]:
        cond = self.binary(0)
        if self.peek() != "?":
            return cond
        self.pos += 1
        a = self.expression()
        self.expect(":")
        b = self.conditional()
        if cond is None:
            return a if a == b else None
        return a if cond else b

    def binary(self, level: int) -> Optional[int]:
        if level == len(_BINARY_LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while self.peek() in _BINARY_LEVELS[level]:
            op = self.items[self.pos]
            self.pos += 1
            left = _apply(op, left, self.binary(level + 1))
        return left

    def unary(self) -> Optional[int]:
        t = self.peek()
        if t in ("!", "~", "-", "+"):
            self.pos += 1
            v = self.unary()
            if v is None:
                return None
            return {"!": int(not v), "~": ~v, "-": -v, "+": v}[t]
        if t == "(":
            self.pos += 1
            v = self.expression()
            self.expect(")")
            return v
        if isinstance(t, str):  # operator where an operand is expected, or end of input
            raise _EvalError(f"unexpected {t!r}")
        self.pos += 1
        return t


def evaluate(expr: str, macros: MacroTable, *, strict: bool = True,
             has_include: Optional[Callable[[Include], bool]] = None) -> Optional[int]:
    """Value of a ``#if`` expression, or ``None`` if unknown or not evaluable.

    :param strict: compiler semantics (unknown identifiers are 0) when
        ``True``; unknown identifiers make the result unknown when ``False``.
    :param has_include: resolves ``__has_include`` operands; without it they
        are unknown.
    """
    try:
        items = _to_values(expand(tokenize(expr), macros), macros, strict, has_include)
        parser = _Parser(items)
        value = parser.expression()
        return value if parser.pos == len(items) else None
    except (_EvalError, RecursionError):
        return None


# --------------------------------------------------------------------------- conditional blocks

class ConditionStack:
    """Tracks nested ``#if`` blocks with three-valued states.

    :attr:`state` is ``True`` (active), ``False`` (skipped) or ``None`` (may
    be active: the condition could not be decided).
    """

    def __init__(self) -> None:
        self._frames: list[list[Tri]] = []  # [parent state, some branch taken, current state]

    @property
    def state(self) -> Tri:
        return self._frames[-1][2] if self._frames else True

    def push(self, condition: Tri) -> None:
        parent = self.state
        self._frames.append([parent, condition, _and3(parent, condition)])

    def elif_(self, condition: Callable[[], Tri]) -> None:
        """``#elif``; ``condition`` is only evaluated when it can matter."""
        if not self._frames:
            return
        frame = self._frames[-1]
        parent, taken = frame[0], frame[1]
        if parent is False or taken is True:
            frame[2] = False
            return
        value = condition()
        frame[2] = _and3(parent, _and3(_not3(taken), value))
        frame[1] = _or3(taken, value)

    def else_(self) -> None:
        if self._frames:
            frame = self._frames[-1]
            frame[2] = _and3(frame[0], _not3(frame[1]))
            frame[1] = True

    def pop(self) -> None:
        if self._frames:
            self._frames.pop()


def _condition(d: Directive, macros: MacroTable, strict: bool,
               has_include: Optional[Callable[[Include], bool]]) -> Tri:
    if d.kind in ("ifdef", "ifndef", "elifdef", "elifndef"):
        name = _first_ident(d.arg)
        value = is_defined(macros, name, strict) if name else None
        return _not3(value) if d.kind.endswith("ndef") else value
    v = evaluate(d.arg, macros, strict=strict, has_include=has_include)
    return None if v is None else v != 0


def run_directives(fd: FileDirectives, macros: MacroTable, *, strict: bool = True,
                   has_include: Optional[Callable[[Include], bool]] = None) -> Iterator[tuple[Directive, Tri]]:
    """Execute the directives of a file and yield the active ``include`` / ``pragma_once`` ones.

    ``macros`` is updated in place by ``#define`` / ``#undef`` (a definition in a
    block of unknown state makes the macro :data:`UNKNOWN_MACRO`). Each yielded
    directive comes with its state: ``True`` (active) or ``None`` (may be
    active). Because this is a generator, a caller may process nested
    includes between two items and the macro state flows through them, as in a
    real translation unit.
    """
    stack = ConditionStack()
    for d in fd.directives:
        kind = d.kind
        if kind in _CONDITIONAL_OPEN:
            stack.push(False if stack.state is False else _condition(d, macros, strict, has_include))
        elif kind in ("elif", "elifdef", "elifndef"):
            stack.elif_(lambda d=d: _condition(d, macros, strict, has_include))
        elif kind == "else":
            stack.else_()
        elif kind == "endif":
            stack.pop()
        else:
            state = stack.state
            if state is False:
                continue
            if kind == "define":
                parsed = parse_define(d.arg)
                if parsed:
                    macros[parsed[0]] = parsed[1] if state else UNKNOWN_MACRO
            elif kind == "undef":
                name = _first_ident(d.arg)
                if name:
                    macros[name] = UNDEFINED if state else UNKNOWN_MACRO
            else:
                yield d, state


def computed_include(d: Directive, macros: MacroTable) -> Optional[Include]:
    """Target of ``#include MACRO`` after macro expansion, if it can be determined."""
    if d.include:
        return d.include
    try:
        return _header_name(list(tokenize(d.arg)), macros, d.line)
    except (_EvalError, RecursionError):  # malformed or hostile macro: treat as not determinable
        return None


# --------------------------------------------------------------------------- presets

#: Common compiler-predefined macros, offered as presets in the UI. A real
#: compiler defines many more; these are the ones that usually select includes.
COMPILER_PRESETS: dict[str, list[str]] = {
    "MSVC (Windows x64, C++17)": ["_WIN32", "_WIN64", "_MSC_VER=1940", "_M_X64=100", "_M_AMD64=100",
                                  "_MSVC_LANG=201703L", "__cplusplus=199711L"],
    "GCC (Linux x86-64, C++17)": ["__GNUC__=13", "__GNUC_MINOR__=2", "__linux__", "__unix__", "__x86_64__",
                                  "__LP64__", "__cplusplus=201703L"],
    "Clang (macOS arm64, C++17)": ["__clang__", "__clang_major__=17", "__GNUC__=4", "__APPLE__", "__MACH__",
                                   "__aarch64__", "__arm64__", "__LP64__", "__cplusplus=201703L"],
    "C++20 (__cplusplus=202002L)": ["__cplusplus=202002L"],
}