"""Do two compiled chunks do the same? Walks both with made-up values and compares what they do.

Registers, block order and hoisted locals differ between two builds of one program, so instructions are a
poor measure. Here every function runs on symbols: a test on something unknown is answered from a hash of
what is tested, so both sides get the same answers, and calls, writes and reads are recorded in order.
A difference is a real one, up to the simplifications below. No difference is evidence, not proof: only
the paths walked count, and `reached` says how much of the function that was.

Simplified: metamethods of arithmetic and comparison are pure; an iterator is a call; a table counts as
private to the function until it is passed on; short paths from a global are constant, as imports are; the
library functions of `tidy.gives_one` return one value, as they do unless the script puts others in their place.
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from hashlib import blake2b

from .reader import Chunk, Function
from .tidy import gives_one

NIL, TRUE, FALSE = ("nil",), ("b", True), ("b", False)
WALKS, STEPS, EFFECTS = 48, 6000, 400
_SKIP = frozenset("NOP BREAK COVERAGE NATIVECALL PREPVARARGS FASTCALL FASTCALL1 FASTCALL2 FASTCALL2K FASTCALL3 "
                  "FASTPCALL CAPTURE".split())
_ARITH = {"ADD": "+", "SUB": "-", "MUL": "*", "DIV": "/", "MOD": "%", "POW": "^", "IDIV": "//"}
_CONST = frozenset(("nil", "b", "n", "s", "v", "i"))


class Table:
    """A table made in the function. `name` is set once anything outside can see it."""
    __slots__ = ("items", "name", "size", "extra")

    def __init__(self):
        self.items, self.name, self.size, self.extra = {}, None, 0, ()


class Closure:
    __slots__ = ("label", "caps", "busy")

    def __init__(self, label):
        self.label, self.caps, self.busy = label, [], False


class Stop(Exception):
    pass


@dataclass(slots=True)
class Result:
    name: str
    path: tuple[int, ...]           # which closure of which closure, from the main function
    same: bool
    reached: float                  # part of the first function's instructions that some walk ran
    why: str = ""
    left: list = field(default_factory=list)    # what each side did, on the first walk that differs
    right: list = field(default_factory=list)


def _hash(what) -> int:
    """The same number in every run, which Python's own hash of text is not."""
    return int.from_bytes(blake2b(repr(what).encode(), digest_size=8).digest(), "little")


def _signed(w):
    return (w >> 16 ^ 0x8000) - 0x8000


def _number(x):
    return ("n", struct.pack("<d", float(x)) if x == x else b"nan")


def _float(v):
    return math.nan if v[1] == b"nan" else struct.unpack("<d", v[1])[0]


def constant(f: Function, i: int):
    kind, v = f.k[i]
    if kind == "nil":
        return NIL
    if kind == "bool":
        return TRUE if v else FALSE
    if kind == "num":
        return _number(v)
    if kind == "str":
        return ("s", v)
    if kind == "vec":
        return ("v", struct.pack("<3f", *v[:3]))         # the fourth part does not exist in Roblox
    if kind == "int":
        return ("i", v)
    raise ValueError(f"constant {kind} used as a value")


def kids(f: Function) -> list[int]:
    """Functions this one creates, in the order of the creating instructions."""
    out = []
    for _, o, w, _ in f.ops:
        if o == "NEWCLOSURE":
            out.append(f.kids[w >> 16])
        elif o == "DUPCLOSURE":
            out.append(f.k[w >> 16][1])
    return out


def _captures(f: Function) -> list[list[tuple[int, int]]]:
    """(kind, register or upvalue) of each closure in `kids` order; kind 0 value, 1 variable, 2 upvalue."""
    out = []
    for _, o, w, _ in f.ops:
        if o in ("NEWCLOSURE", "DUPCLOSURE"):
            out.append([])
        elif o == "CAPTURE":
            out[-1].append((w >> 8 & 255, w >> 16 & 255))
    return out


def _divide(x, y):
    if y:
        return x / y
    return math.copysign(math.inf, math.copysign(1, x) * math.copysign(1, y)) if x and x == x else math.nan


def _arith(op, a, b):
    if a[0] == b[0] == "n":
        x, y = _float(a), _float(b)
        try:
            r = {"+": lambda: x + y, "-": lambda: x - y, "*": lambda: x * y, "/": lambda: _divide(x, y),
                 "%": lambda: x - math.floor(x / y) * y if y else math.nan, "^": lambda: math.pow(x, y),
                 "//": lambda: float(math.floor(x / y)) if y else _divide(x, y)}[op]()
            return _number(r)
        except (ArithmeticError, ValueError):
            pass
    return ("?", _hash((op, a, b)))


class Walk:
    def __init__(self, f: Function, seed: int, lean: float, changing: list[bool], written: frozenset,
                 maps: list[dict[int, int]], own: dict[int, int]):
        self.f, self.seed, self.lean = f, seed, int(lean * 1024)
        self.changing, self.written = changing, written
        self.at = {o[0]: n for n, o in enumerate(f.ops)}
        self.label = {}
        for i, o, _, _ in f.ops:
            if o in ("NEWCLOSURE", "DUPCLOSURE"):
                self.label[i] = len(self.label)
        self.maps, self.own = maps, own                 # upvalue numbers of the closures and of this function
        self.made = {}                                  # {closure: the values it was given, each time}
        self.order = {}                                 # upvalues as first met
        self.trace, self.reads = [], set()
        self.names = 0
        self.ups = {}
        self.seen = set()
        self.cut = False

    # values ---------------------------------------------------------------------------------------------
    def out(self, v):
        """The value as something hashable that means the same on both sides; private tables become public."""
        if isinstance(v, Table):
            if v.name is None:
                self.names += 1
                v.name = ("?", _hash(("table", self.names)))
                keys = [(self.out(k), self.out(x)) for k, x in v.items.items() if x != NIL]
                if all(k[0] in _CONST for k, _ in keys):
                    keys.sort(key=repr)
                self.note(("table", v.name, tuple(keys), tuple(self.out(x) for x in v.extra)), effect=False)
            return v.name
        if isinstance(v, Closure):
            if v.busy:
                return ("self", v.label)
            v.busy = True
            r = ("fn", v.label, tuple(self.out(self.regs.get(r, NIL) if kind == 1 else c) 
                                             for _, kind, r, c in v.caps))
            v.busy = False
            return r
        return v

    def note(self, what, effect=True):
        self.trace.append((what, frozenset(self.reads)))
        self.reads = set()
        if effect:
            self.epoch += 1
        if len(self.trace) > EFFECTS:
            self.cut = True
            raise Stop

    def ask(self, *what):
        h = _hash((self.seed,) + what)
        return (h ^ h >> 17 ^ h >> 31) & 1023 < self.lean

    def true(self, v):
        if isinstance(v, (Table, Closure)):
            return True
        if v[0] in _CONST:
            return v not in (NIL, FALSE)
        return True if v[0] == "path" and v[1][0] in _LIBRARY else self.ask("true", v)

    def equal(self, a, b):
        if a is b:
            return True
        if isinstance(a, Table) and a.name is None or isinstance(b, Table) and b.name is None:
            return False
        a, b = self.out(a), self.out(b)
        if a == b:
            return True
        if a[0] in _CONST and b[0] in _CONST:
            return a[0] == b[0] == "n" and _float(a) == _float(b)
        for x, y in ((a, b), (b, a)):
            if y in (NIL, FALSE) and self.true(x):
                return False
        return self.ask("eq", *sorted((a, b), key=repr))

    def less(self, op, a, b):
        a, b = self.out(a), self.out(b)
        if a[0] == b[0] == "n":
            return _float(a) < _float(b) if op == "lt" else _float(a) <= _float(b)
        return self.ask(op, a, b)

    def get(self, t, k):
        if isinstance(t, Table) and t.name is None:
            k = self.out(k)
            if k in t.items:
                return t.items[k]
            if k[0] in _CONST and not t.extra and all(x[0] in _CONST for x in t.items):
                return NIL
        t, k = self.out(t), self.out(k)
        if t[0] == "path" and k[0] == "s" and len(t[1]) < 3:
            p = t[1] + (k[1],)
            return ("path", _ALIAS.get(p, p))
        self.reads.add((t, k))
        return ("?", _hash(("get", t, k, self.epoch)))

    def set(self, t, k, v):
        if isinstance(t, Table) and t.name is None:
            k = self.out(k)
            if k[0] not in _CONST:
                t.items.pop(k, None)
            t.items[k] = v
        else:
            self.note(("set", self.out(t), self.out(k), self.out(v)))

    def root(self, name):
        return ("?", _hash(("global", name, self.epoch))) if name in self.written else ("path", (name,))

    def up(self, i):
        i = self.own.get(i, i)
        if not isinstance(i, tuple):
            self.order.setdefault(i)
        return i

    # running --------------------------------------------------------------------------------------------
    def list(self, a, n):
        """Values from register a: n - 1 of them, or up to the open end left by the last call."""
        if n:
            return [self.regs.get(r, NIL) for r in range(a, a + n - 1)]
        top, rest = self.top
        return [self.regs.get(r, NIL) for r in range(a, top)] + [rest] * (rest is not None)

    def give(self, a, n, tag):
        if n:
            for i in range(n - 1):
                self.write(a + i, ("?", _hash((tag, i))))
        else:
            self.top = (a, ("rest", tag))

    def write(self, r, v):
        self.regs[r] = v
        if r in self.cells:                              # a variable closures hold
            self.note(("variable", self.cells[r], self.out(v)))

    def run(self):
        f, self.epoch, self.cells, self.top = self.f, 0, {}, (0, ("rest", 0))
        self.sharing = []                                # closures that hold a variable of this function
        self.regs = {i: ("?", _hash(("param", i))) for i in range(f.params)}
        n = steps = 0
        try:
            while True:
                steps += 1
                if steps > STEPS:
                    self.cut = True
                    break
                self.seen.add(n)
                n = self.step(n)
        except Stop:
            pass
        return self

    def step(self, n):
        i, o, w, x = self.f.ops[n]
        if o in _SKIP:
            return n + 1
        f, regs, put = self.f, self.regs, self.write
        a, b, c, d = w >> 8 & 255, w >> 16 & 255, w >> 24, _signed(w)
        R = lambda r: regs.get(r, NIL)
        K = lambda k: constant(f, k)
        jump = lambda yes: self.at[i + 1 + d] if yes else n + 1
        if o == "MOVE":
            put(a, R(b))
        elif o == "LOADNIL":
            put(a, NIL)
        elif o == "LOADB":
            put(a, TRUE if b else FALSE)
            return self.at[i + 1 + c]
        elif o == "LOADN":
            put(a, _number(d))
        elif o == "LOADK":
            put(a, K(w >> 16))
        elif o == "LOADKX":
            put(a, K(x))
        elif o == "GETIMPORT":
            p = [f.k[x >> t & 1023][1] for t in (20, 10, 0)[:x >> 30]]
            v = self.root(p[0])
            for name in p[1:]:
                v = self.get(v, ("s", name))
            put(a, v)
        elif o == "GETGLOBAL":
            put(a, self.root(f.k[x][1]))
        elif o == "SETGLOBAL":
            self.note(("global", f.k[x][1], self.out(R(a))))
        elif o == "GETUPVAL":
            b = self.up(b)
            known = self.ups.get(b)
            put(a, b if isinstance(b, tuple) else known[0] if known and (known[1] == self.epoch or not self.changing[b]) else
                ("?", _hash(("up", b, self.epoch if self.changing[b] else 0))))
        elif o == "SETUPVAL":
            b = self.up(b)
            v = self.out(R(a))
            self.note(("up", b, v))
            self.ups[b] = (v, self.epoch)
        elif o in ("GETTABLE", "GETTABLEKS", "GETUDATAKS", "GETTABLEN"):
            put(a, self.get(R(b), R(c) if o == "GETTABLE" else _number(c + 1) if o == "GETTABLEN" else
                            K(x & 0xffff if o == "GETUDATAKS" else x)))
        elif o in ("SETTABLE", "SETTABLEKS", "SETUDATAKS", "SETTABLEN"):
            self.set(R(b), R(c) if o == "SETTABLE" else _number(c + 1) if o == "SETTABLEN" else
                     K(x & 0xffff if o == "SETUDATAKS" else x), R(a))
        elif o in ("NAMECALL", "NAMECALLUDATA"):
            t = R(b)
            k = K(x & 0xffff if o == "NAMECALLUDATA" else x)
            v = self.get(t, k) if isinstance(t, Table) and t.name is None else \
                ("?", _hash(("method", self.out(t), k, self.epoch)))
            put(a + 1, t)
            put(a, v)
        elif o in ("CALL", "CALLFB"):
            what = ("call", self.out(R(a)), tuple(self.out(v) for v in self.list(a + 1, b)))
            if what[1] == ("path", (b"vector", b"create")) and len(what[2]) in (2, 3) and c == 2 and \
                    all(v[0] == "n" for v in what[2]):   # some compilers make it a constant
                put(a, ("v", struct.pack("<3f", *map(_float, what[2] + (_number(0),) * (3 - len(what[2]))))))
                return n + 1
            self.note(what)
            if not c and what[1][0] == "path" and gives_one(what[1][1]):    # as many as there are, which is one
                self.top = (a + 1, None)
                c = 2
            self.give(a, c, ("result", self.epoch))
        elif o == "RETURN":
            self.note(("return", tuple(self.out(v) for v in self.list(a, b))))
            raise Stop
        elif o in ("JUMP", "JUMPBACK"):
            return jump(True)
        elif o == "JUMPX":
            return self.at[i + 1 + (((w >> 8) ^ 0x800000) - 0x800000)]
        elif o in ("JUMPIF", "JUMPIFNOT"):
            return jump(self.true(R(a)) == (o == "JUMPIF"))
        elif o.startswith("JUMPIF"):
            no = o.startswith("JUMPIFNOT")
            kind = o[9 if no else 6:]
            u, v = R(a), R(x & 255)
            return jump((self.equal(u, v) if kind == "EQ" else self.less(kind.lower(), u, v)) != no)
        elif o.startswith("JUMPXEQK"):
            v = NIL if o == "JUMPXEQKNIL" else (TRUE if x & 1 else FALSE) if o == "JUMPXEQKB" else K(x & 0xffffff)
            return jump(self.equal(R(a), v) != bool(x >> 31))
        elif o in _ARITH:
            put(a, _arith(_ARITH[o], self.out(R(b)), self.out(R(c))))
        elif o in ("SUBRK", "DIVRK"):
            put(a, _arith("-" if o == "SUBRK" else "/", K(b), self.out(R(c))))
        elif o[-1] == "K" and o[:-1] in _ARITH:
            put(a, _arith(_ARITH[o[:-1]], self.out(R(b)), K(c)))
        elif o in ("AND", "OR", "ANDK", "ORK"):
            left, right = R(b), K(c) if o[-1] == "K" else R(c)
            put(a, right if self.true(left) == o.startswith("AND") else left)
        elif o == "NOT":
            put(a, FALSE if self.true(R(b)) else TRUE)
        elif o == "MINUS":
            v = self.out(R(b))
            put(a, _number(-_float(v)) if v[0] == "n" else ("?", _hash(("neg", v))))
        elif o == "LENGTH":
            t = R(b)
            if t[0] == "s" if isinstance(t, tuple) else False:
                put(a, _number(len(t[1])))
            else:
                t = self.out(t)
                self.reads.add((t, "#"))
                put(a, ("?", _hash(("len", t, self.epoch))))
        elif o == "CONCAT":
            parts = []                                   # some compilers join constant strings
            for v in (self.out(R(r)) for r in range(b, c + 1)):
                if v[0] == "s" and parts and parts[-1][0] == "s":
                    parts[-1] = ("s", parts[-1][1] + v[1])
                elif v != ("s", b"") or not parts:
                    parts.append(v)
            put(a, parts[0] if len(parts) == 1 and parts[0][0] == "s" else ("?", _hash(("..", *parts))))
        elif o == "NEWTABLE":
            put(a, Table())
        elif o == "DUPTABLE":
            t = Table()
            for k, v in f.k[w >> 16][1]:
                if v >= 0:
                    t.items[K(k)] = K(v)
            put(a, t)
        elif o == "SETLIST":
            t, values = R(a), self.list(b, c)
            for j, v in enumerate(values):
                if isinstance(v, tuple) and v[0] == "rest":
                    if isinstance(t, Table) and t.name is None:
                        t.extra += (("rest", x + j, v),)
                    else:
                        self.note(("rest", self.out(t), x + j, v))
                else:
                    self.set(t, _number(x + j), v)
        elif o in ("NEWCLOSURE", "DUPCLOSURE"):
            fn = Closure(self.label[i])
            regs[a] = fn                                 # a closure can capture itself
            m, later = n + 1, []
            while m < len(f.ops) and f.ops[m][1] == "CAPTURE":
                cw = f.ops[m][2]
                kind, r = cw >> 8 & 255, cw >> 16 & 255
                place = self.maps[fn.label].get(m - n - 1, m - n - 1)
                if kind == 1:
                    later.append((r, ("in", fn.label, place)))
                mine = self.own.get(r, r)
                fn.caps.append((place, kind, r, R(r) if kind != 2 else
                                mine if isinstance(mine, tuple) else ("?", _hash(("up", mine, 0)))))
                self.seen.add(m)
                m += 1
            self.made.setdefault(fn.label, []).append(
                [("variable", r) if kind == 1 else v if isinstance(v, (Table, Closure)) else ("is", v)
                 for _, kind, r, v in fn.caps])
            fn.caps = sorted({c[0]: c for c in reversed(fn.caps)
                              if not isinstance(c[0], tuple)}.values(), key=lambda c: c[0])
            for _, kind, r, _ in fn.caps:
                if kind == 2:
                    self.up(r)
            if later:
                self.sharing.append(fn)
            put(a, fn)
            for r, name in later:
                self.cells.setdefault(r, name)
            return m
        elif o == "CLOSEUPVALS":
            for r in [r for r in self.cells if r >= a]:
                del self.cells[r]
            for fn in self.sharing:                      # they keep the variable, the register gets another
                fn.caps = [(place, 0, r, R(r)) if kind == 1 and r >= a else (place, kind, r, v)
                           for place, kind, r, v in fn.caps]
        elif o == "GETVARARGS":
            self.give(a, b, "vararg")
        elif o == "FORNPREP":
            limit, step, index = (self.out(R(r)) for r in (a, a + 1, a + 2))
            return n + 1 if self.goes(limit, step, index) else self.at[i + 1 + d]
        elif o == "FORNLOOP":
            step = self.out(R(a + 1))
            index = _arith("+", self.out(R(a + 2)), step)
            regs[a + 2] = index
            return jump(self.goes(self.out(R(a)), step, index))
        elif o.startswith("FORGPREP"):
            return self.at[i + 1 + d]
        elif o == "FORGLOOP":
            self.note(("next", *(self.out(R(a + j)) for j in range(3))))
            for j in range(x & 255):
                regs[a + 3 + j] = ("?", _hash(("item", self.epoch, j)))
            regs[a + 2] = regs[a + 3]
            return jump(self.ask("more", self.epoch))
        else:
            raise ValueError(f"no walk through {o}")
        return n + 1

    def goes(self, limit, step, index):
        down = step[0] == "n" and _float(step) <= 0
        return self.less("le", limit, index) if down else self.less("le", index, limit)


_LIBRARY = frozenset(b"math string table coroutine bit32 utf8 os debug buffer vector task Vector3 CFrame Instance "
                     b"Enum game workspace script".split())
_ALIAS = {(b"Vector3", b"new"): (b"vector", b"create")}


def _writes(c: Chunk) -> frozenset:
    return frozenset(f.k[x][1] for f in c.functions for _, o, _, x in f.ops if o == "SETGLOBAL")


def _walks(f, g, changing, written, mf, mg, of, og, count):
    """Pairs of walks with the same answers, the traces cut to a common length where one ran out."""
    for s in range(count):
        lean = (.5, .85, .2, .7)[s % 4]
        p = Walk(f, s, lean, changing, written, mf, of).run()
        q = Walk(g, s, lean, changing, written, mg, og).run()
        u, v = p.trace, q.trace
        if p.cut or q.cut:
            m = min(len(u), len(v))
            u, v = u[:m], v[:m]
        yield p, q, u, v


def _renumber(f, g, written, mf, mg, of, og) -> dict[int, int]:
    """Upvalues are numbered as the source first names them, so a block written elsewhere renumbers them:
    {number in g: number in f}, by the order in which walks meet them. Each match can change which way the
    walk goes, so it runs again after every one. The function that creates the closure is compared under
    this numbering, so a wrong match shows there."""
    n = max(f.ups, g.ups)
    out, taken = {}, set()                               # numbers of g not matched yet are moved up by n
    for s in range(WALKS):
        lean = (.5, .85, .2, .7)[s % 4]
        met = list(Walk(f, s, lean, [True] * n, written, mf, of).run().order)
        while True:
            own = {i: v if isinstance(v, tuple) else out.get(v, n + v) for i, v in ((i, og.get(i, i)) for i in range(g.ups))}
            x, y = next(((x, y) for x, y in zip(met, Walk(g, s, lean, [True] * 2 * n, written, mg, own).run().order)
                         if x != y), (None, 0))
            if y < n or x in taken:
                break
            out[y - n] = x
            taken.add(x)
    free = [x for x in dict.fromkeys(of.get(i, i) for i in range(f.ups))
            if x not in taken and not isinstance(x, tuple)]
    for y in dict.fromkeys(og.get(i, i) for i in range(g.ups)):
        if y not in out and free and not isinstance(y, tuple):
            out[y] = y if y in free else free[0]
            free.remove(out[y])
    return {i: out.get(og.get(i, i), og.get(i, i)) for i in range(g.ups)}


def _reached(f: Function, own: dict) -> dict[int, dict]:
    """{instruction that can run: {register: constant it surely holds there}}, given the constants some
    upvalues always hold (`if DEBUG then`)."""
    at = {o[0]: n for n, o in enumerate(f.ops)}
    shared = {r for caps in _captures(f) for kind, r in caps if kind == 1}     # a closure can change these
    before: dict[int, dict] = {}
    todo = [(0, {})]
    while todo:
        n, now = todo.pop()
        if n >= len(f.ops):
            continue
        if n in before:
            both = {r: v for r, v in before[n].items() if now.get(r) == v}
            if both == before[n]:
                continue
            now = both
        before[n] = now
        i, o, w, x = f.ops[n]
        a, b = w >> 8 & 255, w >> 16 & 255
        if o == "RETURN":
            continue
        jumps = o.startswith(("JUMP", "FORN", "FORG"))
        to = [n + 1]
        if o in ("JUMP", "JUMPBACK", "JUMPX"):
            to = [at[i + 1 + (((w >> 8) ^ 0x800000) - 0x800000 if o == "JUMPX" else _signed(w))]]
        elif o == "LOADB":
            to = [at[i + 1 + (w >> 24)]]
        elif jumps:
            to.append(at[i + 1 + _signed(w)])
            if o in ("JUMPIF", "JUMPIFNOT") and a in now:
                to = [to[(now[a] not in (NIL, FALSE)) == (o == "JUMPIF")]]
        after = now
        if o.startswith(("CALL", "FOR", "GETVARARGS", "NAMECALL")):            # these write a and what follows
            after = {r: v for r, v in now.items() if r < a}
        elif not jumps and o not in ("CAPTURE", "SETUPVAL"):
            after = {r: v for r, v in now.items() if r != a}
            v = own.get(b) if o == "GETUPVAL" else now.get(b) if o == "MOVE" else NIL if o == "LOADNIL" else \
                (TRUE if b else FALSE) if o == "LOADB" else _number(_signed(w)) if o == "LOADN" else \
                constant(f, w >> 16 if o == "LOADK" else x) if o in ("LOADK", "LOADKX") else None
            if isinstance(v, tuple) and a not in shared:
                after[a] = v
        todo += [(m, after) for m in to]
    return before


def _used(c: Chunk, f: Function, own: dict) -> set[int]:
    """Upvalues `f` or a closure in it reads or writes; the rest are captured for nothing."""
    run = _reached(f, own)
    out = {f.ops[n][2] >> 16 & 255 for n in run if f.ops[n][1] in ("GETUPVAL", "SETUPVAL")}
    where = [n for n, o in enumerate(f.ops) if o[1] in ("NEWCLOSURE", "DUPCLOSURE")]
    for at, kid, caps in zip(where, kids(f), _captures(f)):
        if at in run and any(kind == 2 for kind, _ in caps):
            known = {n: v for n, (kind, r) in enumerate(caps)
                     if isinstance(v := own.get(r) if kind == 2 else run[at].get(r) if kind == 0 else None, tuple)}
            inner = _used(c, c.functions[kid], known)
            out |= {r for n, (kind, r) in enumerate(caps) if kind == 2 and n in inner}
    return out


def _twins(c: Chunk, f, written, own) -> list[dict]:
    """{upvalue: first one that always holds the same value, or the constant it always holds; nil if unused}
    for each closure `f` creates: a local that only copies another, or only names a constant, may or may not survive compiling."""
    made: dict[int, list] = {}
    none = [{}] * len(kids(f))
    for s in range(WALKS if none else 0):
        if s >= 12 and len(made) == len(none) and min(map(len, made.values())) > 5:
            break
        for label, times in Walk(f, s, (.5, .85, .2)[s % 3], [True] * f.ups, written, none, own).run().made.items():
            made.setdefault(label, []).extend(times)
    out = []
    run = _reached(f, own)
    where = [n for n, o in enumerate(f.ops) if o[1] in ("NEWCLOSURE", "DUPCLOSURE")]
    for j, caps in enumerate(_captures(f)):
        first: dict[int, int] = {}
        times = made.get(j, [])
        for n, (kind, r) in enumerate(caps):
            if not times and kind == 0 and r in run.get(where[j], ()):         # no walk came by
                first[n] = run[where[j]][r]
                continue
            value = times[0][n][1] if times and kind != 1 and isinstance(times[0][n], tuple) else None
            if value and value[0] in _CONST and all(t[n] == ("is", value) for t in times):
                first[n] = value
        used = _used(c, c.functions[kids(f)[j]], first)
        for n, (kind, r) in enumerate(caps):
            if n in first:
                continue
            if n not in used:
                first[n] = NIL
                continue
            for m in range(n):
                k, q = caps[m]
                if first.get(m) == m and ((k, q) == (kind, r) or kind != 1 and k != 1 and times and all(
                        t[m] is t[n] or isinstance(t[m], tuple) and t[m] == t[n] for t in times)):
                    first[n] = m
                    break
            else:
                first[n] = n
        out.append(first)
    return out


def compare(a: Chunk, b: Chunk, walks: int = WALKS) -> list[Result]:
    """One result for each function of `a` that has a counterpart in `b`."""
    written = _writes(a) | _writes(b)
    pairs, todo = [], [(a.main, b.main, ())]
    while todo:
        x, y, path = todo.pop()
        f, g = a.functions[x], b.functions[y]
        kf, kg = kids(f), kids(g)
        why = f"creates {len(kg)} functions, not {len(kf)}" if len(kf) != len(kg) else \
            "takes other parameters" if (f.params, f.vararg) != (g.params, g.vararg) else ""
        pairs.append((f, g, path, why))
        if len(kf) == len(kg):
            todo += [(p, q, path + (j,)) for j, (p, q) in enumerate(zip(kf, kg))]
    ours: dict[tuple, dict] = {(): {}}                   # numbers of outer variables, by function
    numbers: dict[tuple, dict] = {(): {}}
    for f, g, path, why in pairs:
        if len(kids(f)) == len(kids(g)):
            for table, c, h in ((ours, a, f), (numbers, b, g)):
                for j, same in enumerate(_twins(c, h, written, table[path])):
                    table[path + (j,)] = same
    for f, g, path, why in reversed(pairs):              # closures before the function that creates them
        n = len(kids(f))
        if why:
            continue
        mf, mg = ([table[path + (j,)] for j in range(n)] for table in (ours, numbers))
        of, og = ours[path], numbers[path]
        if f.ups > 1 and any(u != v for *_, u, v in _walks(f, g, [True] * max(f.ups, g.ups), written, mf, mg, of, og, walks)):
            numbers[path] = _renumber(f, g, written, mf, mg, of, og)
    rematched: set[tuple] = set()
    while (out := _results(pairs, ours, numbers, written, walks, rematched)) is None:
        pass
    return out


def _results(pairs, ours, numbers, written, walks, rematched) -> list[Result] | None:
    """The results under these numbers of outer variables; None if one was changed on the way."""
    out, fixed = [], {(): []}
    for f, g, path, why in pairs:
        # an upvalue that is fixed on either side is fixed
        changing = fixed.get(path, [True] * max(f.ups, g.ups))
        res = Result(f.name, path, not why, 0.0, why)
        out.append(res)
        count = len(kids(f))
        if count == len(kids(g)):
            mf, mg = ([table[path + (j,)] for j in range(count)] for table in (ours, numbers))
            of, og = ours[path], numbers[path]
            for j, (u, v) in enumerate(zip(_captures(f), _captures(g))):
                now = [True] * max(len(u), len(v))
                for caps, places, mine in ((u, mf[j], of), (v, mg[j], og)):
                    for n, (k, r) in enumerate(caps):
                        place, up = places.get(n, n), mine.get(r, r)
                        if not isinstance(place, tuple):
                            now[place] &= k == 1 or k == 2 and not isinstance(up, tuple) and changing[up]
                fixed[path + (j,)] = now
        if why:
            continue
        seen = set()
        for p, _, u, v in _walks(f, g, changing, written, mf, mg, of, og, walks):
            seen |= p.seen
            if u != v:
                at = next((k for k, (m, n) in enumerate(zip(u, v)) if m != n), min(len(u), len(v)))
                m, n = u[at:at + 1], v[at:at + 1]
                res.same = False
                res.why = "reads something else" if m and n and m[0][0] == n[0][0] else "does something else"
                res.left, res.right = u[max(0, at - 1):at + 2], v[max(0, at - 1):at + 2]
                break
        if not res.same and path not in rematched:
            # which outer variables change was not known when they were matched: match again, and compare everything
            # under the new numbers, since a wrong match shows in the function that creates this one
            rematched.add(path)
            other = _renumber(f, g, written, mf, mg, of, og)
            if other != og and all(u == v for *_, u, v in _walks(f, g, changing, written, mf, mg, of, other, walks)):
                numbers[path] = other
                return None
        res.reached = len(seen) / len(f.ops)
    return out
