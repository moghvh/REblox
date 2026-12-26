"""Luau source text from the syntax tree of `lift`: names for the variables, then the statements."""
from __future__ import annotations

import math
import re
import struct
import sys
from itertools import zip_longest

from .lift import COMPARE, OPEN, Func, N, Var, blocks_of, lift
from .names import IDENT, KEYWORDS, infer, said
from .reader import read
from .tidy import Single, is_open, tidy

ORDER = {"or": 1, "and": 2, "..": 4, "+": 5, "-": 5, "*": 6, "/": 6, "//": 6, "%": 6, "^": 8,
         **dict.fromkeys(COMPARE, 3)}
UNARY_ORDER, ATOM = 7, 10
PREFIX = frozenset(("var", "up", "global", "import", "field", "index", "call", "mcall"))
WIDTH = 100
TAB = 4
TYPES = {1: "boolean", 2: "number", 3: "string", 4: "{}", 5: "(...any) -> ...any", 6: "thread", 9: "buffer"}
FEW = 40        # characters of arguments that a line break would not make easier to read
LONG = 60       # characters of a text of several lines, from where it is written with its line breaks


def text(b: bytes) -> str:
    return b.decode("utf-8", "replace")


def variable(key: bytes) -> str:
    """The name of a global; no compiler puts anything but an identifier there, so anything else is damage."""
    if not is_name(key):
        raise ValueError("global that is not an identifier")
    return text(key)


def is_name(b: bytes) -> bool:
    s = b.decode("latin-1")
    return bool(IDENT.match(s)) and s not in KEYWORDS


_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t", '"': '\\"', "\\": "\\\\"}


def quote(b: bytes) -> str:
    out = []
    for c in b.decode("utf-8", "surrogateescape"):
        n = ord(c)
        if c in _ESCAPES:
            out.append(_ESCAPES[c])
        elif 0xDC80 <= n <= 0xDCFF:
            out.append(f"\\x{n - 0xDC00:02X}")
        elif n < 32 or n == 127:
            out.append(f"\\x{n:02X}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def literal(b: bytes) -> str:
    """A string, in long brackets if it has several lines and nothing that needs an escape."""
    s = quote(b)
    if b.count(b"\n") < 2 or len(s) <= LONG or re.search(rb"[^\n\t -~\x80-\xff]", b) or "\\x" in s:
        return s
    level = ""
    while f"]{level}]".encode() in b + b"]":
        level += "="
    return f"[{level}[\n{b.decode()}]{level}]"


def bracketed(s: str) -> str:
    """The text of an expression between square brackets."""
    return f"[ {s} ]" if s[0] == "[" else f"[{s}]"


def number(v: float) -> str:
    if v != v:
        return "0/0"
    if math.isinf(v):
        return "math.huge" if v > 0 else "-math.huge"
    if v == int(v) and abs(v) < 1e15:
        return ("-" if math.copysign(1, v) < 0 else "") + str(abs(int(v)))
    s = re.sub(r"e([-+])0", r"e\1", repr(v)).replace("e+", "e")
    if v == int(v):                         # 1e15 and up
        whole = str(int(v))
        digits = whole.rstrip("0")
        s = min(s.removesuffix(".0"), whole, f"{digits}e{len(whole) - len(digits)}", key=len)
    return s


def component(v: float) -> str:
    """The shortest number that is the same with 32 bits, which is all a vector keeps."""
    if v != v or math.isinf(v) or v == int(v) or abs(v) > 3e38 or struct.unpack("<f", struct.pack("<f", v))[0] != v:
        return number(v)
    return number(next(x for d in range(1, 18) if struct.pack("<f", x := float(f"{v:.{d}g}")) == struct.pack("<f", v)))


def comment(s: str) -> str:
    """Text of the game for a comment of one line: a line break in it would end the comment and start code."""
    return re.sub(r"[\x00-\x1f\x7f]", lambda m: f"\\x{ord(m[0]):02X}", s)


def _globals(f: Func, out: set) -> None:
    def expr(n):
        if n.op == "global" or n.op == "setg":
            out.add(text(n.a))
        elif n.op == "import":
            out.add(text(n.a[0]))
        elif n.op == "fn":
            _globals(n.a, out)
        for c in n.k:
            expr(c)

    def block(b):
        for s in b:
            expr(s)
            for c in blocks_of(s):
                block(c)
    block(f.body)


class _Printer:
    def __init__(self, main: Func, vector: str):
        self.vector = vector
        self.reserved = set(KEYWORDS) | {"continue", "math", "select", "table", vector.split(".")[0]}
        _globals(main, self.reserved)
        self.single = Single(main, self.reserved)
        self.bare: dict[Var, int] = {}
        self.taken: set = set()
        self.outer: list[set] = []                      # names of the functions around this one
        self.vararg: list[bool] = []

    # -------- names

    def _unique(self, base: str) -> str:
        name, n = base, 1
        while name in self.taken or name in self.reserved:
            n += 1
            name = f"{base}_{n}" if base[-1].isdigit() else f"{base}{n}"
        self.taken.add(name)
        return name

    def _numbered(self, letter: str) -> str:
        """A name that says nothing. It never repeats one of a function around this one: two `v1` at a glance are one."""
        n = 1
        while any(f"{letter}{n}" in names for names in (self.taken, self.reserved, *self.outer)):
            n += 1
        self.taken.add(f"{letter}{n}")
        return f"{letter}{n}"

    def _names(self, f: Func) -> None:
        def name(v: Var, hint=""):
            if v in done:
                return
            done.add(v)
            hint = v.name or hint
            hint = hint if isinstance(hint, str) else text(hint)
            if hint == "self" and "self" in self.taken:     # a method that makes another object
                hint = "object"
            v.name = self._unique(hint) if hint and IDENT.match(hint) else self._numbered("v")

        # a loop variable nobody reads is `_`, unless the script means something by that name
        blank = "_" if "_" not in self.reserved | self.taken else self._unique("_")
        done: set = set()
        for p in f.params:
            done.add(p)
            p.name = self._unique(p.name) if p.name else self._numbered("p")

        def block(stmts):
            for s in stmts:
                if s.op in ("set", "local"):
                    for v in s.a:
                        if s.k or v.name:
                            name(v, said(s.k[0]) if s.k and len(s.a) == 1 else "")
                elif s.op == "assign":
                    for op, v, _ in s.a:
                        if op == "set":
                            name(v)
                elif s.op == "forn":
                    v = s.a[0][0]
                    name(v, "i") if v.uses else None
                elif s.op == "forg":
                    vs = s.a[0]
                    by = s.k[0]
                    ipairs = by.op == "call" and by.k[0].op == "import" and by.k[0].a == (b"ipairs",)
                    for v, h in zip(vs, ("i" if ipairs else "k", "v")):
                        if v.uses:
                            name(v, h)
                    for v in vs:
                        if v.uses:
                            name(v)
                for v in s.a[0] if s.op in ("forn", "forg") else ():
                    if v not in done:
                        done.add(v)
                        v.name = v.name or blank
                for b in blocks_of(s):
                    block(b)
        block(f.body)

    # -------- expressions

    def sub(self, n: N, least: int, ind: str) -> str:
        s, p = self.expr(n, ind)
        return s if p >= least else f"({s})"

    def prefix(self, n: N, ind: str) -> str:
        s = self.expr(n, ind)[0]
        return s if n.op in PREFIX and s[0] != "`" else f"({s})"

    def items(self, kids, ind: str, wanted: int | None = None) -> list[str]:
        """The texts of a list of values. `wanted`: how many of them have a use, where more would do no harm."""
        out = [self.expr(c, ind)[0] for c in kids]
        if out and len(out) != wanted:
            out[-1] = self.last(kids[-1], out[-1])
        return out

    def last(self, c: N, s: str) -> str:
        """The last value of a list: parentheses cut a call or `...` down to one, unless it gives no more anyway."""
        cut = c.op in ("call", "va") and c.a == 1 or c.op == "mcall" and c.a[1] == 1
        return f"({s})" if cut and s[0] != "`" and not self.single.gives(c) else s

    def interpolated(self, n: N, ind: str) -> str | None:
        """`("a%*b"):format(x)`, which is how the compiler stores a string with values in it."""
        name, results = n.a
        # a constant value would become part of the text, an open call could give several
        if name != b"format" or results != 1 or n.k[0].op != "str" or any(c.op == "str" for c in n.k[1:]) \
                or is_open(n.k[-1]):
            return None
        parts = re.split(rb"(%.?)", n.k[0].a, flags=re.S)
        marks = parts[1::2]
        if not set(marks) <= {b"%%", b"%*"} or not 0 < marks.count(b"%*") == len(n.k) - 1:
            return None
        values = iter(n.k[1:])
        out = []
        for i, part in enumerate(parts):
            if part == b"%*" and i % 2:
                e = self.expr(next(values), ind)[0]
                out.append(f"{{ {e}}}" if e[0] == "{" else f"{{{e}}}")
            else:
                part = b"%" if i % 2 else part
                out.append(quote(part)[1:-1].replace('\\"', '"').replace("`", "\\`").replace("{", "\\{"))
        return "`" + "".join(out) + "`"

    def member(self, obj: str, key: bytes) -> str:
        return f"{obj}.{text(key)}" if is_name(key) else f"{obj}[{quote(key)}]"

    def expr(self, n: N, ind: str) -> tuple[str, int]:
        o = n.op
        if o == "var":
            if n.a.reg == OPEN - 1:
                return f"table.unpack({n.a.name}, 1, {n.a.name}.n)", ATOM
            return n.a.name, ATOM
        if o == "up":
            return n.a[0].name, ATOM
        if o in ("nil", "true", "false"):
            return o, ATOM
        if o == "num":
            s = number(n.a)
            return s, 6 if s == "0/0" else UNARY_ORDER if s[0] == "-" else ATOM
        if o == "int":
            return f"{n.a}i", UNARY_ORDER if n.a < 0 else ATOM
        if o == "str":
            return literal(n.a), ATOM
        if o == "vec":
            return f"{self.vector}({', '.join(map(component, n.a[:3]))})", ATOM
        if o == "import":
            s = variable(n.a[0])
            for key in n.a[1:]:
                s = self.member(s, key)
            return s, ATOM
        if o == "global":
            return variable(n.a), ATOM
        if o == "field":
            return self.member(self.prefix(n.k[0], ind), n.a), ATOM
        if o == "index":
            return f"{self.prefix(n.k[0], ind)}{bracketed(self.expr(n.k[1], ind)[0])}", ATOM
        if o == "bin":
            p = ORDER[n.a]
            right = n.a == "^"
            return (f"{self.sub(n.k[0], p + right, ind)} {n.a} "
                    f"{self.sub(n.k[1], UNARY_ORDER if right else p + 1, ind)}"), p
        if o in ("and", "or"):
            p = ORDER[o]
            return f" {o} ".join(self.sub(c, p, ind) for c in n.k), p
        if o == "un":
            s = self.sub(n.k[0], UNARY_ORDER, ind)
            if n.a == "-" and s[0] == "-":
                s = f"({s})"
            return ("not " if n.a == "not" else n.a) + s, UNARY_ORDER
        if o == "cat":
            return " .. ".join(self.sub(c, 5, ind) for c in n.k), 4
        if o == "ifx":
            parts = []
            while n.op == "ifx":
                parts.append(f"if {self.expr(n.k[0], ind)[0]} then {self.expr(n.k[1], ind)[0]}")
                n = n.k[2]
            return " else".join(parts) + f" else {self.expr(n, ind)[0]}", 0
        if o == "call":
            return self.call(self.prefix(n.k[0], ind), n.k[1:], ind), ATOM
        if o == "mcall":
            name = n.a[0]
            if s := self.interpolated(n, ind):
                return s, ATOM
            if is_name(name):
                return self.call(f"{self.prefix(n.k[0], ind)}:{text(name)}", n.k[1:], ind), ATOM
            raise ValueError("method name that is not an identifier")
        if o == "va":
            return "...", ATOM
        if o == "fn":
            return "function" + self.function(n.a, ind), ATOM
        if o == "table":
            return self.table(n, ind), ATOM
        raise ValueError(f"no text for {o}")

    def call(self, f: str, kids, ind: str) -> str:
        args = self.items(kids, ind)
        s = f"{f}({', '.join(args)})"
        if len(s) + TAB * len(ind) <= WIDTH or len(args) < 2 or sum(map(len, args)) < FEW or "\n" in s:
            return s
        return f"{f}(\n" + ",\n".join(f"{ind}\t{a}" for a in args) + f"\n{ind})"

    def table(self, n: N, ind: str) -> str:
        parts, k, deep = [], 0, ind + "\t"
        last = len(n.a) - 1
        for i, tag in enumerate(n.a):
            if tag is ...:
                parts.append(f"{bracketed(self.expr(n.k[k], deep)[0])} = {self.expr(n.k[k + 1], deep)[0]}")
                k += 2
                continue
            c = n.k[k]
            k += 1
            if c.op == "hole":
                continue
            s = self.expr(c, deep)[0]
            if tag is None:
                parts.append(self.last(c, s) if i == last else s)
            else:
                parts.append(f"{text(tag) if is_name(tag) else f'[{quote(tag)}]'} = {s}")
        line = "{" + ", ".join(parts) + "}"
        if len(line) <= WIDTH and "\n" not in line:
            return line
        return "{\n" + "".join(f"{deep}{p},\n" for p in parts) + ind + "}"

    def type(self, t: int) -> str:
        """The annotation of a parameter, where the bytecode says more than that it is some object."""
        s = self.vector.removesuffix(".new") if t & 127 == 8 else TYPES.get(t & 127, "")
        if t > 127 and s:
            s = f"({s})?" if "->" in s else s + "?"
        return s and f": {s}"

    def function(self, f: Func, ind: str) -> str:
        """Parameters and body, from the opening parenthesis to `end`."""
        self.outer.append(self.taken)
        self.taken = {v.name for v, _ in f.caps}
        self._names(f)
        # `self` stays bare: a method is written without it
        params = [p.name + self.type(t) * (p.name != "self") for p, t in zip_longest(f.params, f.f.types, fillvalue=0)]
        params += ["..."] * bool(f.vararg)
        body = self.block(f.body, ind + "\t")
        self.taken = self.outer.pop()
        head = f"({', '.join(params)})"
        return f"{head}\n{body}{ind}end" if body else f"{head} end"

    # -------- statements

    def block(self, stmts: list[N], ind: str) -> str:
        out: list[str] = []
        apart = False       # a function of several lines stands between blank ones
        for s in tidy(stmts, self.bare):
            t = self.stmt(s, ind)
            was, apart = apart, bool(s.k) and s.k[-1].op == "fn" and s.op != "ret" and "\n" in t
            if out and t.startswith("("):
                out[-1] += ";"
            if out and (was or apart):
                out.append("")
            out.append(ind + t)
        return "".join(t + "\n" for t in out)

    def assign(self, target: str, value: N, ind: str) -> str:
        """`x = value`, or `x += y` when the value starts from `x`."""
        if (value.op == "bin" and value.a not in COMPARE or value.op == "cat" and len(value.k) == 2) \
                and value.k[0].op in ("var", "up", "global") and self.expr(value.k[0], ind)[0] == target:
            return f"{target} {value.a or '..'}= {self.expr(value.k[1], ind)[0]}"
        return f"{target} = {self.expr(value, ind)[0]}"

    def stmt(self, s: N, ind: str) -> str:
        o = s.op
        if o in ("set", "local"):
            names = ", ".join(v.name for v in s.a)
            word = "local " if o == "local" else ""
            if not s.k:
                return word + names
            e = s.k[0]
            if is_open(e):
                s.a[0].reg = OPEN - 1
                return f"{word}{names} = table.pack({self.expr(e, ind)[0]})"
            if len(s.a) > 1:
                return f"{word}{names} = {self.expr(e, ind)[0]}"
            if word:
                if e.op == "nil":
                    return word + names
                if e.op == "fn" and (e.a.name or any(v is s.a[0] for v, _ in e.a.caps)):
                    return f"local function {names}{self.function(e.a, ind)}"
                return f"{word}{names} = {self.expr(e, ind)[0]}"
            return self.assign(names, e, ind)
        if o == "assign":
            left, k = [], 0
            for op, a, n in s.a:
                kids = s.k[k:k + n]
                k += n
                if op == "setf":
                    left.append(self.member(self.prefix(kids[0], ind), a))
                elif op == "seti":
                    left.append(self.prefix(kids[0], ind) + bracketed(self.expr(kids[1], ind)[0]))
                else:
                    left.append(variable(a) if op == "setg" else (a[0] if op == "setup" else a).name)
            return f"{', '.join(left)} = {', '.join(self.items(s.k[k:], ind, wanted=len(s.a)))}"
        if o == "setup":
            return self.assign(s.a[0].name, s.k[0], ind)
        if o == "setg":
            name = variable(s.a)
            if s.k[0].op == "fn" and _same(s.k[0].a.name, s.a):
                return f"function {name}{self.function(s.k[0].a, ind)}"
            return self.assign(name, s.k[0], ind)
        if o == "setf":
            obj, e = s.k
            left = self.member(self.prefix(obj, ind), s.a)
            if e.op == "fn" and _same(e.a.name, s.a) and is_name(s.a) and obj.op in ("var", "up"):
                rest = self.function(e.a, ind)
                if e.a.params and e.a.params[0].name == "self":         # the same function: `:` only adds `self`
                    left = f"{self.prefix(obj, ind)}:{text(s.a)}"
                    rest = "(" + rest.removeprefix("(self").removeprefix(", ")
                return f"function {left}{rest}"
            return f"{left} = {self.expr(e, ind)[0]}"
        if o == "seti":
            return f"{self.prefix(s.k[0], ind)}{bracketed(self.expr(s.k[1], ind)[0])} = {self.expr(s.k[2], ind)[0]}"
        if o == "update":
            return f"{self.expr(s.k[0], ind)[0]} {s.a}= {self.expr(s.k[1], ind)[0]}"
        if o == "setlist":
            items = ", ".join(self.items(s.k[1:], ind))
            into, last = self.expr(s.k[0], ind)[0], s.k[-1]
            if is_open(last) \
                    or last.op == "var" and last.a.reg == OPEN - 1:
                return f"(function(...) table.move({{...}}, 1, select(\"#\", ...), {s.a}, {into}) end)({items})"
            return f"table.move({{{items}}}, 1, {len(s.k) - 1}, {s.a}, {into})"
        if o == "ret":
            return f"return {', '.join(self.items(s.k, ind))}" if s.k else "return"
        if o == "expr":
            return self.expr(s.k[0], ind)[0]
        if o in ("break", "continue"):
            return o
        if o == "if":
            return self.conditional(s, ind)
        deep = ind + "\t"
        if o == "while":
            return f"while {self.expr(s.k[0], ind)[0]} do\n{self.block(s.a, deep)}{ind}end"
        if o == "do":
            return f"do\n{self.block(s.a, deep)}{ind}end"
        if o == "repeat":
            return f"repeat\n{self.block(s.a, deep)}{ind}until {self.expr(s.k[0], ind)[0]}"
        if o == "forn":
            first, limit, step = (self.expr(c, ind)[0] for c in s.k)
            by = "" if s.k[2].op == "num" and s.k[2].a == 1 else f", {step}"
            return f"for {s.a[0][0].name} = {first}, {limit}{by} do\n{self.block(s.a[1], deep)}{ind}end"
        if o == "forg":
            k = list(s.k)
            while len(k) > 1 and k[-1].op == "nil":
                k.pop()
            names = ", ".join(v.name for v in s.a[0])
            return f"for {names} in {', '.join(self.items(k, ind))} do\n{self.block(s.a[1], deep)}{ind}end"
        raise ValueError(f"no text for statement {o}")

    def condition(self, c: N, ind: str) -> str:
        """What stands between `if` and `then`: a long one is broken in front of its outermost `and`s or `or`s."""
        parts, rest = [], [c]
        while rest:
            e = rest.pop()
            if e.op == c.op and c.op in ("and", "or"):
                rest += reversed(e.k)
            else:
                parts.append(self.sub(e, ORDER.get(c.op, 0) if e is not c else 0, ind))
        s = f" {c.op} ".join(parts)
        if len(s) + TAB * len(ind) + len("elseif  then") <= WIDTH or len(parts) < 2 or "\n" in s:
            return f" {s} "
        return f"\n{ind}\t" + f"\n{ind}\t{c.op} ".join(parts) + f"\n{ind}"

    def conditional(self, s: N, ind: str) -> str:
        out, word = [], "if"
        while True:
            out.append(f"{word}{self.condition(s.k[0], ind)}then\n{self.block(s.a[0], ind + chr(9))}")
            rest = s.a[1]
            if len(rest) != 1 or rest[0].op != "if":
                break
            s, word = rest[0], "elseif"
        if rest:
            out.append(f"else\n{self.block(rest, ind + chr(9))}")
        return ind.join(out) + ind + "end"


def _same(name, key: bytes) -> bool:
    return bool(name) and (name if isinstance(name, bytes) else name.encode()) == key


def decompile(bytecode: bytes, encoded: bool | None = None, vector: str = "Vector3.new") -> str:
    """Luau source for a serialized chunk; raises when the bytecode holds something the source cannot express."""
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, 20000))
    try:
        main = lift(read(bytecode, encoded))
        p = _Printer(main, vector)
        head = ""
        if main.caps:
            p.taken = {v.name for v, _ in main.caps}
            head = f"-- values from the enclosing script: {', '.join(v.name for v, _ in main.caps)}\n"
        infer(main)
        p._names(main)
        return head + p.block(main.body, "")
    finally:
        sys.setrecursionlimit(limit)
