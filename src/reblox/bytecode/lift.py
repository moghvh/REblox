"""Luau bytecode to a syntax tree: registers become variables, jumps become statements.

The tree keeps the order in which the bytecode evaluates things. A temporary is folded into the expression that uses
it only when nothing that could notice the difference is evaluated in between.
"""
from __future__ import annotations

import re
from collections import defaultdict

from .live import Unsupported
from .reader import Chunk, Function

COMPARE = frozenset(("==", "~=", "<", "<=", ">", ">="))
BINARY = {"ADD": "+", "SUB": "-", "MUL": "*", "DIV": "/", "MOD": "%", "POW": "^", "IDIV": "//"}
UNARY = {"NOT": "not", "MINUS": "-", "LENGTH": "#"}
SPLITS = frozenset(("JUMPIF JUMPIFNOT JUMPIFEQ JUMPIFLE JUMPIFLT JUMPIFNOTEQ JUMPIFNOTLE JUMPIFNOTLT JUMPXEQKNIL "
                    "JUMPXEQKB JUMPXEQKN JUMPXEQKS").split())
FORPREP = frozenset("FORNPREP FORGPREP FORGPREP_INEXT FORGPREP_NEXT".split())
LATCH = frozenset("JUMPBACK FORNLOOP FORGLOOP".split())
SILENT = frozenset("NOP BREAK COVERAGE NATIVECALL PREPVARARGS FASTCALL FASTCALL1 FASTCALL2 FASTCALL2K FASTCALL3 "
                   "FASTPCALL CLOSEUPVALS CAPTURE".split())
OPEN = -1                   # "as many values as there are"
MAX_COPY = 14               # nodes of a shared tail that may be written twice instead of guarded by a flag
MAX_COPIES = 60
MAX_LOCALS = 150            # Luau allows 200 in a function; above this, `do` blocks end the short-lived ones early
MAX_GROUP = 50              # locals in one such block
MAX_NEST = 8                # an `if` around the rest of a loop, nested deeper than this, becomes `continue`


NAME = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*\Z")


class Var:
    """One variable of the source, or a temporary that no expression could absorb."""
    __slots__ = ("reg", "defs", "uses", "cap", "keep", "name", "param", "func", "loop")

    def __init__(self, reg: int = -1, func=None):
        self.reg = reg
        self.func = func
        self.defs = self.uses = 0
        self.cap = False            # shared with a closure and assigned afterwards
        self.keep = False           # certainly a named local in the source
        self.name = ""
        self.param = self.loop = False


class N:
    """Syntax node: kind, attribute, children in evaluation order."""
    __slots__ = ("op", "a", "k", "at")

    def __init__(self, op: str, a=None, k=()):
        self.op, self.a, self.k = op, a, list(k)
        self.at = -1                # the instruction that made the value, where known


class Table(N):
    __slots__ = ("room", "count", "template", "listed")

    def __init__(self, tags=(), kids=(), room=0, template=(), listed=False):
        super().__init__("table", list(tags), kids)     # tags: None positional, a name, or `...` for [key] = value
        self.room = room                                # stores that still belong to the constructor
        self.count = 0
        self.listed = listed                            # those stores come before the list of items: no doubt about them
        self.template = dict(template)                  # key: index of its placeholder


class Func:
    __slots__ = ("f", "params", "body", "caps", "name", "vararg")

    def __init__(self, f: Function):
        self.f, self.name, self.vararg = f, f.name, f.vararg
        self.params: list[Var] = []
        self.body: list[N] = []
        self.caps: list[tuple[Var, bool]] = []          # (variable, may change after capture)


# ------------------------------------------------------------------ properties of expressions

STORES = frozenset(("set", "setf", "seti", "setup", "setg"))


# Tables of Luau and the engine that nothing writes to. Any other global can hold a table that a call changes.
FIXED = frozenset(b"""bit32 buffer coroutine debug math os string table task utf8 vector Axes BrickColor CatalogSearchParams CFrame Color3
    ColorSequence ColorSequenceKeypoint Content DateTime DockWidgetPluginGuiInfo Enum Faces FloatCurveKey Font Instance
    NumberRange NumberSequence NumberSequenceKeypoint OverlapParams PathWaypoint PhysicalProperties Random Ray RaycastParams
    Rect Region3 Region3int16 RotationCurveKey SharedTable TweenInfo UDim UDim2 Vector2 Vector2int16 Vector3 Vector3int16""".split())


def _own(n: N) -> int:
    """What evaluating the node itself touches: 0 nothing, 1 reads shared state, 2 may run a metamethod, 3 a call."""
    o = n.op
    if o == "call" or o == "mcall":
        return 3
    if o in ("field", "index", "bin", "cat"):
        return 2
    if o == "un":
        return 0 if n.a == "not" else 2
    if o == "global" or o == "import" and len(n.a) > 1 and n.a[0] not in FIXED:
        return 1
    if o == "up":
        return 1 if n.a[1] else 0
    if o == "var":
        return 1 if n.a.cap else 0
    return 0


def effect(n: N) -> int:
    e = _own(n)
    for c in n.k:
        if e == 3:
            break
        e = max(e, effect(c))
    return e


def is_bool(n: N) -> bool:
    if n.op in ("true", "false"):
        return True
    if n.op == "bin":
        return n.a in COMPARE
    if n.op == "un":
        return n.a == "not"
    return n.op in ("and", "or") and all(map(is_bool, n.k))


def _nots(n: N, flip: bool) -> int:
    """How many `not` the condition (or its opposite) needs."""
    if n.op == "un" and n.a == "not":
        return _nots(n.k[0], not flip)
    if n.op in ("and", "or"):
        return sum(_nots(c, flip) for c in n.k)
    return int(flip and not (n.op == "bin" and n.a in ("==", "~=")) and n.op not in ("true", "false"))


def negate(n: N) -> N:
    if n.op == "un" and n.a == "not":
        return n.k[0]
    if n.op == "bin" and n.a in ("==", "~="):
        return N("bin", "~=" if n.a == "==" else "==", n.k)
    if n.op in ("true", "false"):
        return N("false" if n.op == "true" else "true")
    if n.op in ("and", "or") and _nots(n, True) <= _nots(n, False):
        return N("or" if n.op == "and" else "and", None, map(negate, n.k))
    return N("un", "not", [n])


def mentions(n: N, v: Var) -> bool:
    if n.op == "var":
        return n.a is v
    if n.op == "fn":
        return any(c is v for c, _ in n.a.caps)
    return any(mentions(c, v) for c in n.k)


def settled(n: N) -> bool:
    """Whether only an assignment in this function can change what the value is."""
    return n.op in ("nil", "true", "false", "num", "str") or n.op == "var" and not n.a.cap \
        or n.op == "table" and all(map(settled, n.k))


def written(s: N) -> list[Var]:
    """The locals a statement writes, with everything inside it."""
    own = s.a if s.op == "set" else assigned(s)
    return own + [v for b in blocks_of(s) for t in b for v in written(t)]


def touches(s: N, v: Var) -> bool:
    """Whether the statement, with everything inside it, has the variable."""
    if any(mentions(c, v) for c in s.k) or s.op == "set" and any(x is v for x in s.a):
        return True
    return v in assigned(s) or any(touches(t, v) for b in blocks_of(s) for t in b)


def _copied(n: N, i: int) -> bool:
    """Whether the compiler copies a plain variable at this place as soon as it gets there."""
    return n.op in ("call", "ret", "cat", "set", "and", "or", "ifx", "forn", "forg", "table", "setlist") \
        or n.op == "mcall" and i > 0


def assigned(s: N) -> list[Var]:
    """The locals a multiple assignment writes."""
    return [a for op, a, _ in s.a if op == "set"] if s.op == "assign" else []


def blocks_of(s: N) -> list[list[N]]:
    if s.op == "if":
        return [b for b in s.a if b]
    if s.op == "while":
        return [s.a]
    if s.op in ("repeat", "do"):
        return [s.a]
    if s.op in ("forn", "forg"):
        return [s.a[1]]
    return []


# ------------------------------------------------------------------ one function

class _Node:
    __slots__ = ("id", "pos", "stmts", "term")

    def __init__(self, id, pos, stmts, term):
        self.id, self.pos, self.stmts = id, pos, stmts
        self.term = term            # ("go", id) | ("if", condition statement, id if true, id if false) | ("stop",)


class _Lifter:
    def __init__(self, chunk: Chunk, f: Function, ups: list[tuple[Var, bool]], depth: int = 0, count=None):
        if depth > 190:
            raise Unsupported("functions nested too deeply")
        self.chunk, self.f, self.ups, self.depth = chunk, f, ups, depth
        self.out = Func(f)
        self.out.caps = ups
        self.copies = 0
        self.count = count or [0]       # functions lifted so far, shared by the whole chunk

    # -------- control flow graph

    def _split(self):
        ops = []
        for i, o, w, x in self.f.ops:
            if o == "CAPTURE":
                if not ops or ops[-1][1] not in ("NEWCLOSURE", "DUPCLOSURE"):
                    raise Unsupported("capture without a closure")
                ops[-1][4].append((w >> 8 & 255, w >> 16 & 255))
            else:
                ops.append((i, o, w, x, []))
        self.ops = ops
        self.at = at = {op[0]: n for n, op in enumerate(ops)}

        def target(i, w):
            t = i + 1 + ((w >> 16 ^ 0x8000) - 0x8000)
            if t not in at:
                raise Unsupported("jump into the middle of an instruction")
            return t

        starts, goes = {0}, {}
        for i, o, w, x, _ in ops:
            after = i + 1 + (o in _LONG)
            if o in ("JUMP", "JUMPBACK"):
                goes[i] = (target(i, w),)
            elif o == "JUMPX":
                t = i + 1 + ((w >> 8 ^ 0x800000) - 0x800000)
                goes[i] = (t,)
            elif o in SPLITS:
                goes[i] = (after, target(i, w))
            elif o == "RETURN":
                goes[i] = ()
            elif o == "LOADB" and w >> 24:
                goes[i] = (i + 1 + (w >> 24),)
            elif o in FORPREP or o in ("FORNLOOP", "FORGLOOP"):
                goes[i] = (after, target(i, w))
            else:
                continue
            starts.update(goes[i])
            if o in LATCH:
                starts.add(i)
            starts.add(after)
        starts = sorted(s for s in starts if s in at)
        # blocks[id] = [position, ops, successors]; id is the first word, loop variables get their own block at .5
        self.blocks = blocks = {}
        self.loops = []
        ends = starts[1:] + [self.f.ops[-1][0] + 9]
        prep = {}
        for s, e in zip(starts, ends):
            body = []
            n = at[s]
            while n < len(ops) and ops[n][0] < e:
                body.append(ops[n])
                n += 1
            last = body[-1]
            blocks[s] = [s, body, list(goes[last[0]]) if last[0] in goes else [e] if e in at else []]
        for s in list(blocks):
            _, body, succ = blocks[s]
            i, o, w, x, _ = body[-1]
            a = w >> 8 & 255
            if o == "FORNPREP":
                v = i + 0.5
                # the compiler may send the "no turns at all" jump further along than the end of the loop
                latch = [b for b in blocks if blocks[b][1][-1][1] == "FORNLOOP" and blocks[b][2][1] == succ[0]]
                end = blocks[latch[0]][2][0] if latch else succ[1]
                blocks[v] = [v, [(v, "LOOPVARS", a + 2, 1, [])], [succ[0]]]
                prep[s] = (v, latch[0] if latch else None, end)
                blocks[s][2] = [v, end]
            elif o in FORPREP:
                latch = succ[1]
                li, lo, lw, lx, _ = blocks[latch][1][0]
                if lo != "FORGLOOP":
                    raise Unsupported("generic loop without its end")
                v = i + 0.5
                blocks[v] = [v, [(v, "LOOPVARS", a + 3, lx & 255, [])], [succ[0]]]
                prep[s] = (v, latch, blocks[latch][2][0])
                blocks[s][2] = [v, latch]
                blocks[latch][2][1] = v
        for s, (v, latch, _) in prep.items():
            if latch is not None:
                blocks[latch][2][1] = v
        # what can run
        seen, todo = {0}, [0]
        while todo:
            for t in blocks[todo.pop()][2]:
                if t not in seen:
                    seen.add(t)
                    todo.append(t)
        for s in [s for s in blocks if s not in seen]:
            del blocks[s]
        self.preds = preds = defaultdict(list)
        for s, (_, _, succ) in blocks.items():
            for t in succ:
                preds[t].append(s)
        self.prep = {s: p for s, p in prep.items() if s in blocks}

    # -------- variables

    def _uses_defs(self):
        """Registers each instruction reads and writes; calls with open argument lists are resolved on the way."""
        out = {}
        for _, body, _ in self.blocks.values():
            top = None
            for i, o, w, x, caps in body:
                a, b, c = w >> 8 & 255, w >> 16 & 255, w >> 24
                u, d = (), ()
                if o in ("LOADNIL", "LOADB", "LOADN", "LOADK", "LOADKX", "GETGLOBAL", "GETUPVAL", "GETIMPORT",
                         "NEWTABLE", "DUPTABLE"):
                    d = (a,)
                elif o in ("NEWCLOSURE", "DUPCLOSURE"):
                    d = (a,)
                elif o in ("MOVE", "GETTABLEKS", "GETUDATAKS", "GETTABLEN", "ADDK", "SUBK", "MULK", "DIVK", "MODK",
                           "POWK", "IDIVK", "ANDK", "ORK", "NOT", "MINUS", "LENGTH"):
                    u, d = (b,), (a,)
                elif o in ("SETGLOBAL", "SETUPVAL", "JUMPIF", "JUMPIFNOT", "JUMPXEQKNIL", "JUMPXEQKB", "JUMPXEQKN",
                           "JUMPXEQKS"):
                    u = (a,)
                elif o in ("GETTABLE", "ADD", "SUB", "MUL", "DIV", "MOD", "POW", "IDIV", "AND", "OR"):
                    u, d = (b, c), (a,)
                elif o in ("SUBRK", "DIVRK"):
                    u, d = (c,), (a,)
                elif o == "SETTABLE":
                    u = (b, c, a)
                elif o in ("SETTABLEKS", "SETUDATAKS", "SETTABLEN"):
                    u = (b, a)
                elif o in ("NAMECALL", "NAMECALLUDATA"):
                    u, d = (b,), (a, a + 1)
                elif o in ("CALL", "CALLFB"):
                    if b:
                        u = tuple(range(a, a + b))
                    else:
                        if top is None:
                            raise Unsupported("open call without open values")
                        u = tuple(range(a, top))
                    top = None
                    if c:
                        d = tuple(range(a, a + c - 1))
                    else:
                        top = a
                elif o == "GETVARARGS":
                    if b:
                        d = tuple(range(a, a + b - 1))
                    else:
                        top = a
                elif o == "RETURN":
                    if b:
                        u = tuple(range(a, a + b - 1))
                    else:
                        if top is None:
                            raise Unsupported("open return without open values")
                        u = tuple(range(a, top))
                elif o == "SETLIST":
                    if c:
                        u = (a, *range(b, b + c - 1))
                    else:
                        if top is None:
                            raise Unsupported("open list without open values")
                        u = (a, *range(b, top))
                    top = None
                elif o == "CONCAT":
                    u, d = tuple(range(b, c + 1)), (a,)
                elif o in SPLITS:
                    u = (a, x & 255)
                elif o in FORPREP:
                    u = (a, a + 1, a + 2)
                elif o == "LOOPVARS":
                    d = tuple(range(w, w + x))
                elif o not in SILENT and o not in LATCH and o not in ("JUMP", "JUMPX"):
                    raise Unsupported(f"instruction {o}")
                out[i] = (u, d)
        return out

    def _webs(self):
        """Give every read and write of a register the variable it belongs to."""
        up = []

        def new():
            up.append(len(up))
            return len(up) - 1

        def find(x):
            while up[x] != x:
                up[x] = up[up[x]]
                x = up[x]
            return x

        def join(x, y):
            x, y = find(x), find(y)
            if x != y:
                up[max(x, y)] = min(x, y)

        blocks, preds = self.blocks, self.preds
        ud = self._uses_defs()
        order = sorted(blocks)
        # registers shared with a closure and not closed yet, at the start of each block
        shared = {s: frozenset() for s in order}

        def after(s):
            cur = set(shared[s])
            for i, o, w, x, caps in blocks[s][1]:
                if o == "CLOSEUPVALS":
                    cur = {r for r in cur if r < (w >> 8 & 255)}
                cur.update(r for t, r in caps if t == 1)
            return cur

        if any(c for b in blocks.values() for op in b[1] for c in op[4]):
            todo = list(order)
            while todo:
                s = todo.pop()
                cur = after(s)
                for t in blocks[s][2]:
                    if not cur <= shared[t]:
                        shared[t] = shared[t] | cur
                        todo.append(t)
        entry: dict = {}
        want: list = []

        def at_entry(s, r):
            k = (s, r)
            if k not in entry:
                entry[k] = new()
                want.append(k)
            return entry[k]

        use, dfn, leave, cap = {}, {}, {}, set()
        start = {r: new() for r in range(self.f.params)}
        for s in order:
            cur: dict = {}
            open_ = set(shared[s])

            def get(r):
                if r not in cur:
                    cur[r] = at_entry(s, r)
                return cur[r]

            for i, o, w, x, caps in blocks[s][1]:
                u, d = ud[i]
                for r in u:
                    use[i, r] = get(r)
                for r in d:
                    v = new()
                    if r in open_:
                        join(v, get(r))
                    cur[r] = v
                    dfn[i, r] = v
                if o == "CLOSEUPVALS":
                    open_ = {r for r in open_ if r < (w >> 8 & 255)}
                for t, r in caps:
                    if t < 2:
                        use[i, r, "c"] = get(r)
                        if t == 1:
                            open_.add(r)
                            cap.add(cur[r])
            leave[s] = cur
        while want:
            s, r = want.pop()
            e = entry[s, r]
            if s == 0 and r in start:
                join(e, start[r])
            for p in preds[s]:
                join(e, leave[p][r] if r in leave[p] else at_entry(p, r))
        # a parameter keeps its register to the end; a value moved down into a register replaces the local living there
        cap = {find(c) for c in cap}
        kept = {find(v) for v in start.values()}
        for s in order:
            for i, o, w, x, _ in blocks[s][1]:
                if o == "MOVE" and (w >> 16 & 255) < (w >> 8 & 255):
                    kept.add(find(use[i, w >> 16 & 255]))
        line = defaultdict(list)
        for (i, r), v in dfn.items():
            line[r].append((i, v))
        moves = {i for s in order for i, o, w, x, _ in blocks[s][1] if o == "MOVE" and (w >> 16 & 255) > (w >> 8 & 255)}
        taken = defaultdict(list)
        for s in order:
            for i, _, _, _, caps in blocks[s][1]:
                for t, r in caps:
                    if t < 2:
                        taken[r].append((s, i))
        ahead: dict = {}

        def later(r, j):
            """Whether a closure may already hold what register `r` had when instruction `j` writes it."""
            for s, i in taken.get(r, ()):
                if s not in ahead:
                    seen, todo = set(), list(blocks[s][2])
                    while todo:
                        t = todo.pop()
                        if t not in seen:
                            seen.add(t)
                            todo += blocks[t][2]
                    ahead[s] = seen
                at = home[j]
                if at in ahead[s] or at == s and i < j:
                    return True
            return False

        turns = [(v, end, dfn[v, r]) for v, _, end in self.prep.values() if v in blocks
                 for r in ud[v][1]]

        def outlives(x, i):
            """Whether variable `x` belongs to a loop that instruction `i` is not in: it is out of scope there."""
            x = find(x)
            return any(find(t) == x and not at < i < end for at, end, t in turns)

        home = {op[0]: s for s in order for op in blocks[s][1]}
        for r, l in line.items():
            l.sort()
            if r in start:
                for i, v in l:
                    if find(v) != find(start[r]) and not later(r, i):
                        join(v, start[r])
                continue
            for (_, p), (i, v) in zip(l, l[1:]):
                if i in moves and find(p) in kept and not later(r, i) and not outlives(p, i):
                    join(p, v)
                    kept.add(find(p))
        cap = {find(c) for c in cap}
        used = {find(v) for v in use.values()}
        # `local x` or `local x = 0` whose value is always overwritten: keep it with the variable it declares
        where = defaultdict(list)
        for (i, r), v in dfn.items():
            where[r].append((i, v))
        for l in where.values():
            l.sort()
        # moved down from a temporary: the target of an assignment, even if nothing reads it
        lowered = {find(dfn[i, w >> 8 & 255]) for s in order for i, o, w, x, _ in blocks[s][1]
                   if o == "MOVE" and (w >> 16 & 255) > (w >> 8 & 255)}
        first = {}
        for l in where.values():
            for i, v in l:
                first.setdefault(find(v), i)
        for s in order:
            for i, o, w, x, _ in blocks[s][1]:
                if o in ("LOADNIL", "LOADN", "LOADK", "LOADKX") or o == "LOADB" and not w >> 24:
                    r = w >> 8 & 255
                    if find(dfn[i, r]) in used:
                        continue
                    nxt = next((v for j, v in where[r] if j > i), None)
                    if nxt is not None and find(nxt) not in cap and first[find(nxt)] > i and not outlives(nxt, i) \
                            and (find(nxt) in used or find(nxt) in lowered) \
                            and all(find(nxt) != find(v) for v in start.values()):
                        first[find(nxt)] = i
                        join(dfn[i, r], nxt)
        names = {}
        for name, lo, hi, r in self.f.locals:
            got = [v for (i, q), v in dfn.items() if q == r and lo <= i < hi]
            got += [v for k, v in use.items() if k[1] == r and lo <= k[0] < hi]
            if lo == 0 and r in start:
                got.append(start[r])
            else:
                before = [(i, v) for i, v in where[r] if i < lo]
                if before and before[-1][0] >= lo - 2:
                    got.append(before[-1][1])
            for v in got[1:]:
                join(got[0], v)
            if got:
                names[got[0]] = name
        cap = {find(c) for c in cap}
        self.var: dict = {}

        def var(v, r):
            v = find(v)
            if v not in self.var:
                self.var[v] = Var(r, self.out)
                self.var[v].cap = v in cap
            return self.var[v]

        self.uses = {k: var(v, k[1]) for k, v in use.items()}
        self.defs = {k: var(v, k[1]) for k, v in dfn.items()}
        for v in self.defs.values():
            v.defs += 1
        for i, (u, _) in ud.items():
            for r in u:
                self.uses[i, r].uses += 1
        for k, v in self.uses.items():
            if len(k) == 3:
                v.uses += 1
        for r, v in start.items():
            p = var(v, r)
            p.param = p.keep = True
            p.defs += 1
            self.out.params.append(p)
        for v, name in names.items():
            v = var(v, -1)
            v.name, v.keep = name, True
        self.defpos = {id(v): i for (i, r), v in self.defs.items()}
        self.live_at = set(entry)

    # -------- instructions to statements

    def _use(self, i, r) -> N:
        return N("var", self.uses[i, r])

    def _constant(self, k) -> N:
        t, v = self.f.k[k]
        if t == "nil":
            return N("nil")
        if t == "bool":
            return N("true" if v else "false")
        if t in ("num", "str", "vec", "int"):
            return N(t, v)
        raise Unsupported(f"constant of kind {t} as a value")

    def _name(self, k) -> bytes:
        t, v = self.f.k[k]
        if t != "str":
            raise Unsupported("name that is not a string")
        return v

    def _room(self, i, r, hint) -> tuple[int, bool]:
        """How many of the stores after an empty table belong to its constructor, and whether a list of items shows it."""
        n = self.at[i] + 1
        kinds, upto, listed = [], 0, False
        slots, size = 0, self.ops[self.at[i]][3]        # `{[1] = a, [2] = b}` asks for list space and has no list
        while n < len(self.ops):
            j, o, w, x, caps = self.ops[n]
            n += 1
            a, b, c = w >> 8 & 255, w >> 16 & 255, w >> 24
            if j not in self._ud:
                continue
            if o in LATCH or o in FORPREP:
                break
            if o == "SETLIST" and a == r:
                upto, listed = len(kinds), True
                if not c:
                    break
                continue
            if o in ("SETTABLEKS", "SETTABLE", "SETTABLEN") and b == r:
                if a == r or o == "SETTABLE" and c == r:
                    break
                # `t["&"] = x` after an empty table gets no room; `{["&"] = x}` does
                slots += o == "SETTABLEN" and c == slots
                kinds.append(o == "SETTABLEKS" and NAME.match(self._name(x)) is not None)
                continue
            u, d = self._ud[j]
            if r in u or r in d or any(t < 2 and q == r for t, q in caps):
                break
        full = 1 << hint - 1 if hint else 0
        if listed:                      # only a constructor has a list, and the size asked for counts its own fields
            upto = max(upto, min(len(kinds), full))
        elif hint:
            if not all(kinds[:full]) or full > 32 and len(kinds) >= full // 2:
                upto = min(len(kinds), full)
        if not listed:
            upto = max(upto, min(slots, size))
        return upto, listed

    def _closure(self, i, f: Function, caps) -> N:
        ups = []
        for t, r in caps:
            if t == 2:
                ups.append(self.ups[r])
            else:
                v = self.uses[i, r, "c"]
                v.keep = True
                ups.append((v, t == 1))
        if len(ups) != f.ups:
            raise Unsupported("closure with missing captures")
        # inlining repeats a function a few times; damaged data can repeat it without end
        self.count[0] += 1
        if self.count[0] > 4096 + 16 * len(self.chunk.functions):
            raise Unsupported("functions repeated too often")
        return N("fn", _Lifter(self.chunk, f, ups, self.depth + 1, self.count).run())

    def _order(self, i, low, high):
        """Operands are evaluated into rising registers, so a later one in a lower register is a local."""
        if high < low:
            self.uses[i, high].keep = True

    def _lift_block(self, s) -> _Node:
        f, out = self.f, []
        pos, body, succ = self.blocks[s]
        term = ("go", succ[0]) if succ else ("stop",)
        tail = None                     # the open value waiting for its reader

        method = None                   # a method lookup waiting for its call

        def put(i, r, value, temp_above=None):
            v = self.defs[i, r]
            if temp_above is not None and temp_above < r and value.k and value.k[0].op == "var":
                value.k[0].a.keep = True
            # a builtin and its locals are fetched after the other arguments
            if o not in ("GETIMPORT", "MOVE") and not (fast and o == "GETUPVAL"):
                value.at = i
            self.push(out, N("set", [v], [value]))

        def args(i, regs, is_open):
            nonlocal tail
            l = [self._use(i, r) for r in regs]
            if is_open:
                tail.uses += 1
                l.append(N("var", tail))
                tail = None
            return l

        def results(i, a, n, value):
            nonlocal tail
            if n == OPEN:
                tail = Var(a, self.out)
                tail.defs = 1
                self.push(out, N("set", [tail], [value]))
            else:
                self.push(out, N("set", [self.defs[i, r] for r in range(a, a + n)], [value]))

        last, fast = None, False
        for i, o, w, x, caps in body:
            a, b, c = w >> 8 & 255, w >> 16 & 255, w >> 24
            if o.startswith("FASTCALL"):
                fast = True
            elif last and last[0] in ("CALL", "CALLFB"):
                fast = False
            d = (w >> 16 ^ 0x8000) - 0x8000
            if o in SILENT or o in ("JUMP", "JUMPX") or o in LATCH:
                pass
            elif o == "LOADNIL":
                put(i, a, N("nil"))
            elif o == "LOADB":
                put(i, a, N("true" if b else "false"))
            elif o == "LOADN":
                put(i, a, N("num", float(d)))
            elif o == "LOADK":
                put(i, a, self._constant(w >> 16))
            elif o == "LOADKX":
                put(i, a, self._constant(x))
            elif o == "MOVE":
                v = self.uses[i, b]
                if b < a:
                    v.keep = True
                put(i, a, self._use(i, b))
            elif o == "GETGLOBAL":
                put(i, a, N("global", self._name(x)))
            elif o == "SETGLOBAL":
                self.push(out, N("setg", self._name(x), [self._use(i, a)]))
            elif o == "GETUPVAL":
                put(i, a, N("up", self.ups[b]))
            elif o == "SETUPVAL":
                self.push(out, N("setup", self.ups[b], [self._use(i, a)]))
            elif o == "GETIMPORT":
                put(i, a, N("import", tuple(self._name(x >> t & 1023) for t in (20, 10, 0)[:x >> 30])))
            elif o in ("GETTABLEKS", "GETUDATAKS"):
                put(i, a, N("field", self._name(x if o == "GETTABLEKS" else x & 0xFFFF), [self._use(i, b)]), b)
            elif o == "GETTABLE":
                self._order(i, b, c)
                put(i, a, N("index", None, [self._use(i, b), self._use(i, c)]), b)
            elif o == "GETTABLEN":
                put(i, a, N("index", None, [self._use(i, b), N("num", c + 1.0)]), b)
            elif o in ("SETTABLEKS", "SETUDATAKS"):
                key = self._name(x if o == "SETTABLEKS" else x & 0xFFFF)
                self._order(i, b, a)
                self.push(out, N("setf", key, [self._use(i, b), self._use(i, a)]), i)
            elif o == "SETTABLE":
                self._order(i, b, c)
                self._order(i, b, a)
                self._order(i, c, a)
                self.push(out, N("seti", None, [self._use(i, b), self._use(i, c), self._use(i, a)]), i)
            elif o == "SETTABLEN":
                self._order(i, b, a)
                self.push(out, N("seti", None, [self._use(i, b), N("num", c + 1.0), self._use(i, a)]), i)
            elif o == "NEWCLOSURE":
                put(i, a, self._closure(i, self.chunk.functions[f.kids[w >> 16]], caps))
            elif o == "DUPCLOSURE":
                t, k = f.k[w >> 16]
                if t != "closure":
                    raise Unsupported("closure constant expected")
                put(i, a, self._closure(i, self.chunk.functions[k], caps))
            elif o in ("NAMECALL", "NAMECALLUDATA"):
                method = i, self._name(x if o == "NAMECALL" else x & 0xFFFF), self._use(i, b)
                if b < a:
                    method[2].a.keep = True
            elif o in ("CALL", "CALLFB"):
                regs, _ = self._ud[i]
                if method:
                    if (method[0], a) not in self.defs or self.uses[i, a] is not self.defs[method[0], a]:
                        raise Unsupported("method looked up away from its call")
                    value = N("mcall", [method[1], c - 1], [method[2], *args(i, regs[2:], not b)])
                    method = None
                else:
                    value = N("call", c - 1, args(i, regs, not b))
                if c == 1:
                    self.push(out, N("expr", None, [value]))
                else:
                    results(i, a, c - 1, value)
            elif o == "GETVARARGS":
                results(i, a, b - 1, N("va", b - 1))
            elif o == "RETURN":
                # `return x` reads a local where it lives; a copy first means the value came out of an expression
                self.push(out, N("ret", b == 2 and last == ("MOVE", a), args(i, self._ud[i][0], not b)))
            elif o.endswith("K") and o[:-1] in BINARY:
                put(i, a, N("bin", BINARY[o[:-1]], [self._use(i, b), self._constant(c)]), b)
            elif o in ("SUBRK", "DIVRK"):
                put(i, a, N("bin", BINARY[o[:3]], [self._constant(b), self._use(i, c)]))
            elif o in BINARY:
                self._order(i, b, c)
                put(i, a, N("bin", BINARY[o], [self._use(i, b), self._use(i, c)]), b)
            elif o in ("AND", "OR"):
                put(i, a, N(o.lower(), None, [self._use(i, b), self._use(i, c)]), b)
            elif o in ("ANDK", "ORK"):
                put(i, a, N(o[:-1].lower(), None, [self._use(i, b), self._constant(c)]), b)
            elif o == "CONCAT":
                put(i, a, N("cat", None, [self._use(i, r) for r in range(b, c + 1)]))
            elif o in UNARY:
                put(i, a, N("un", UNARY[o], [self._use(i, b)]), b)
            elif o == "NEWTABLE":
                room, listed = self._room(i, a, b)
                put(i, a, Table(room=room, listed=listed))
            elif o == "DUPTABLE":
                t, keys = f.k[w >> 16]
                if t != "table":
                    raise Unsupported("table template expected")
                tags = [self._name(k) for k, _ in keys]
                put(i, a, Table(tags, [self._constant(v) if v >= 0 else N("hole") for _, v in keys], 0,
                                {t: n for n, t in enumerate(tags) if keys[n][1] < 0}))
            elif o == "SETLIST":
                regs, _ = self._ud[i]
                self.push(out, N("setlist", x, args(i, regs, not c)), i)
            elif o in SPLITS:
                term = ("if", self._test(i, o, a, x, out), succ[0], succ[1])
            elif o == "FORNPREP":
                self.push(out, N("forn", [None, None], [self._use(i, a + 2), self._use(i, a), self._use(i, a + 1)]))
                term = ("go", succ[1])
            elif o in FORPREP:
                self.push(out, N("forg", [None, None], [self._use(i, a + n) for n in range(3)]))
                term = ("go", self.prep[s][2])
            elif o == "LOOPVARS":
                for r in range(w, w + x):
                    self.defs[i, r].loop = self.defs[i, r].keep = True
            last = o, a
        return _Node(s, pos, out, term)

    def _test(self, i, o, a, x, out) -> N:
        """The condition under which execution falls through."""
        left = self._use(i, a)
        if o == "JUMPIF":
            c = N("un", "not", [left])
        elif o == "JUMPIFNOT":
            c = left
        elif o.startswith("JUMPXEQK"):
            if o == "JUMPXEQKNIL":
                right = N("nil")
            elif o == "JUMPXEQKB":
                right = N("true" if x & 1 else "false")
            else:
                right = self._constant(x & 0xFFFFFF)
            c = N("bin", "==" if x >> 31 else "~=", [left, right])
        else:
            right = self._use(i, x & 255)
            kind = o.replace("JUMPIFNOT", "").replace("JUMPIF", "")

            def born(n):
                v = n.a
                return self.defpos.get(id(v), -1) if v.defs == 1 and not v.keep else -1

            op = {"EQ": "==", "LE": "<=", "LT": "<"}[kind]
            pair = [left, right]
            const = {id(s.a[0]) for s in out[-2:] if s.op == "set" and s.k[0].op in ("num", "str")}
            swap = born(left) > born(right) >= 0 if id(left.a) not in const or id(right.a) in const else True
            if swap:
                pair.reverse()
                op = {"==": "==", "<=": ">=", "<": ">"}[op]
            c = N("bin", op, pair)
            if not o.startswith("JUMPIFNOT"):
                c = negate(c)
        t = N("test", None, [c])
        self.absorb(out, t)
        return t

    # -------- folding statements together

    def push(self, out: list[N], s: N, at: int = -1) -> None:
        while out:
            m = self.merge(out[-1], s)
            if m is None:
                if s.op in ("setf", "seti", "setlist") and self.late(out, s, at):
                    continue
                break
            out.pop()
            s = m
        s = self.tidy(s)
        while s.op == "ret" and out and out[-1].op == "if":
            t = self._either(out[-1], s)
            if t is None:
                break
            out.pop()
            s = t
        out.append(s)
        self.spread(out)
        s = self.gather(out)
        if s is not None:
            self.push(out, s)

    @staticmethod
    def late(out: list[N], s: N, at: int) -> bool:
        """Make a table right before its next items when nothing in between has it: the work between is theirs."""
        v = s.k[0].a if s.k[0].op == "var" else None
        n = len(out) - 1
        while n >= 0 and not (out[n].op == "set" and out[n].a[0] is v):
            if touches(out[n], v):
                return False
            n -= 1
        if not 0 <= n < len(out) - 1 or not len(out[n].a) == v.defs == 1 or out[n].k[0].op != "table":
            return False
        table, between = out[n].k[0], out[n + 1:]
        if s.op != "setlist" and not (table.listed and table.room):
            return False
        if any(mentions(table, x) for t in between for x in written(t)) or not (
                all(map(settled, table.k)) or all(t.op == "set" and all(map(settled, t.k)) for t in between)):
            return False
        made = out.pop(n)
        table.at = max(table.at, at)
        out.append(made)
        return True

    def _either(self, p: N, s: N) -> N | None:
        """`if c then return x end  return y` where the value was moved into place first is `return if c then x else y`."""
        yes, no = p.a
        if no or len(yes) != 1 or yes[0].op != "ret" or not (s.a or yes[0].a):
            return None
        x, y = yes[0].k, s.k
        if len(x) != 1 or len(y) != 1 or any(k.op == "va" and k.a != 1 or k.op == "call" and k.a != 1
                                             or k.op == "mcall" and k.a[1] != 1 for k in (x[0], y[0])):
            return None
        return N("ret", True, [self._choice(p.k[0], x[0], y[0])])

    @staticmethod
    def spread(out: list[N]) -> None:
        """`local p, q = f()  a = p  b = q` with `a` and `b` older than `p` is `a, b = f()`."""
        n = 0
        while n < len(out):
            s = out[-1 - n]
            if s.op != "set" or len(s.a) != 1 or s.k[0].op != "var" or s.a[0].reg >= s.k[0].a.reg:
                break
            n += 1
        if n < 2 or n >= len(out):
            return
        call, moves = out[-1 - n], out[len(out) - n:]
        if call.op != "set" or len(call.a) != n:
            return
        to = {id(s.k[0].a): s.a[0] for s in moves}
        if len(to) != n or len({id(v) for v in to.values()}) != n or any(
                id(v) not in to or v.defs != 1 or v.uses != 1 or v.cap or v.keep for v in call.a):
            return
        call.a = [to[id(v)] for v in call.a]
        del out[len(out) - n:]

    @staticmethod
    def gather(out: list[N]) -> N | None:
        """`local p, q = x, y  t.a = p  b = q` where nothing else reads `p` and `q` is `t.a, b = x, y`."""
        n, temps, set_ = 0, [], []
        while n < len(out):
            s = out[-1 - n]
            if s.op not in STORES or s.op == "set" and len(s.a) != 1:
                break
            x = s.k[-1]
            if x.op != "var" or any(c.op not in ("var", "up", "str", "num") for c in s.k[:-1]):
                break
            v = x.a
            if s.op == "set":
                if s.a[0].reg >= v.reg or s.a[0].defs < 2 and not s.a[0].param:
                    break
                if any(mentions(c, s.a[0]) for t in out[len(out) - n:] for c in t.k[:-1]):
                    return None         # a later target would be read before the assignment, not after
                set_.append(s.a[0])
            if v.defs == v.uses == 1 and not (v.cap or v.keep or v.param or v.loop):
                temps.append(v)
            elif not temps:
                return None
            n += 1
        k = len(temps)
        if k < 2 or n + k > len(out) or len({id(v) for v in set_}) != len(set_):
            return None
        first = out[len(out) - n - k:len(out) - n]
        if any(s.op != "set" or len(s.a) != 1 or s.a[0] is not v for s, v in zip(first, reversed(temps))):
            return None
        value = {id(s.a[0]): s.k[0] for s in first}
        stores = out[len(out) - n:]
        del out[len(out) - n - k:]
        return N("assign", [(s.op, s.a[0] if s.op == "set" else s.a, len(s.k) - 1) for s in stores],
                 [c for s in stores for c in s.k[:-1]] + [value.get(id(s.k[-1].a), s.k[-1]) for s in stores])

    def absorb(self, out: list[N], s: N) -> None:
        """Like `push`, for a condition that stays outside the list."""
        while out and out[-1].op == "set" and self.inline(out[-1], s):
            out.pop()

    def tidy(self, s: N) -> N:
        """`t.x = t.x + y` with the very same table and key is `t.x += y`."""
        if s.op in ("setf", "seti") and s.k[-1].op in ("bin", "cat") and s.k[-1].a not in COMPARE:
            value = s.k[-1]
            left = value.k[0]
            if (left.op == "field" and s.op == "setf" and left.a == s.a or left.op == "index" and s.op == "seti") \
                    and all(x.op == y.op and x.op in ("var", "up", "str", "num") and x.a == y.a
                            for x, y in zip(left.k, s.k)) and (value.op == "bin" or len(value.k) == 2):
                for x in left.k:
                    if x.op == "var":
                        x.a.uses -= 1
                target = N(left.op, left.a, s.k[:-1])
                return N("update", value.a or "..", [target, value.k[1]])
        return s

    def merge(self, p: N, s: N) -> N | None:
        if p.op != "set":
            return None
        value = p.k[0]
        if len(p.a) != 1:
            if s.op == "forg" and value.op in ("call", "mcall", "va") and len(p.a) == len(s.k) == 3 and all(
                    x.op == "var" and x.a is v and v.defs == v.uses == 1 and not v.cap for x, v in zip(s.k, p.a)):
                if value.op == "mcall":
                    value.a[1] = OPEN
                else:
                    value.a = OPEN
                s.k = [value]
                return s
            return None
        v = p.a[0]
        if value.op == "table" and s.op in ("setf", "seti", "setlist") and s.k[0].op == "var" and s.k[0].a is v:
            return self._fold(p, value, v, s)
        if s.op == "if" and not v.cap:
            m = self._shortcut(p, value, v, s)
            if m is not None:
                return m
        if self.inline(p, s):
            return self.tidy(s)
        return None

    def _fold(self, p, table, v, s) -> N | None:
        rest = s.k[1:]
        if any(mentions(c, v) for c in rest) or v.cap and any(effect(c) == 3 for c in rest):
            return None
        if s.op == "setlist":
            if s.a != table.count + 1:
                return None
            table.count += len(rest)
            table.a += [None] * len(rest)
            table.k += rest
        elif s.op == "setf" and s.a in table.template:
            n = table.a.index(s.a)
            del table.template[s.a]
            later = [m for m in range(n + 1, len(table.k)) if table.k[m].op not in ("hole", "nil", "true", "false",
                                                                                      "num", "str")]
            if later:
                del table.a[n], table.k[n]
                table.a.append(s.a)
                table.k.append(rest[0])
            else:
                table.k[n] = rest[0]
        elif table.room:
            table.room -= 1
            table.a.append(s.a if s.op == "setf" else ...)
            table.k += rest
        else:
            return None
        v.uses -= 1
        return p

    def _as_value(self, stmts, v) -> tuple[N, int] | None:
        """The value a branch gives to `v`, if that is all it does, and how many assignments that took."""
        if not stmts or len(stmts) != 1:
            return None
        s = stmts[0]
        if s.op == "set" and len(s.a) == 1 and s.a[0] is v:
            return s.k[0], 1
        if s.op == "if":
            x, y = self._as_value(s.a[0], v), self._as_value(s.a[1], v)
            if x and y:
                return self._choice(s.k[0], x[0], y[0]), x[1] + y[1]
        return None

    @staticmethod
    def _choice(c, x, y) -> N:
        if is_bool(c):
            if x.op == "true" and y.op == "false":
                return c
            if x.op == "false" and y.op == "true":
                return negate(c)
        return N("ifx", None, [c, x, y])

    def _shortcut(self, p, value, v, s) -> N | None:
        """`r = a; if r then r = b end` is `r = a and b`, and its relatives."""
        if s.a[1] or value.op in ("and", "or") and value.a:     # `a and b or c` jumps past the second test, this did not
            return None
        got = self._as_value(s.a[0], v)
        if got is None or mentions(got[0], v) or got[1] > 1 and got[1] + 1 != v.defs:
            return None
        e, n = got
        c = s.k[0]
        if c.op == "var" and c.a is v:
            kind, left, gone = "and", value, 1
        elif c.op == "un" and c.a == "not" and c.k[0].op == "var" and c.k[0].a is v:
            kind, left, gone = "or", value, 1
        elif mentions(c, v) or not is_bool(c) or value.op not in ("true", "false"):
            return None
        elif value.op == "false":
            kind, left, gone = "and", c, 0
        else:
            kind, left, gone = "or", negate(c), 0
        v.uses -= gone
        v.defs -= n
        return N("set", [v], [N(kind, "jumps", [left, e])])

    def inline(self, p: N, s: N) -> bool:
        """Put the value of `p` where `s` uses it, if the order of evaluation allows."""
        if len(p.a) != 1:
            return False
        v, value = p.a[0], p.k[0]
        if v.defs != 1 or v.uses != 1 or v.cap or v.keep:
            return False
        if s.op in ("while", "repeat"):     # the test runs on every pass, the value was worked out once
            return False
        seen = 0
        born, moved = self.defpos.get(id(v), 1 << 60), False

        def walk(n):
            nonlocal seen, moved
            late = 0
            for i, c in enumerate(n.k):
                if c.op == "var":
                    if c.a is v:
                        return n, i
                    if c.a.cap:
                        if _copied(n, i):
                            seen = max(seen, 1)
                        else:
                            late = 1
                elif i and n.op in ("and", "or", "ifx"):
                    seen = max(seen, effect(c))
                else:
                    if c.op == "table" and c.at > born:
                        moved = True
                    r = walk(c)
                    if r:
                        return r
                # something evaluated before this place was made after the value: the value had a name
                moved = moved or c.at > born
            seen = max(seen, late, _own(n) if n.op != "test" else 0)
            return None

        spot = walk(s)
        if not spot or moved:
            return False
        n, i = spot
        if i and n.op in ("and", "or", "ifx"):
            return False
        e = effect(value)
        if e and seen and (e > 1 or seen > 1):
            return False
        if value.op == "var" and value.a.cap and not _copied(n, i):
            return False
        if value.op == "table" and any(c.op == "hole" for c in value.k):
            value.a = [t for t, c in zip(value.a, value.k) if c.op != "hole"]
            value.k = [c for c in value.k if c.op != "hole"]
        n.k[i] = value
        return True

    # -------- jumps to statements

    def run(self) -> Func:
        self._split()
        self._ud = self._uses_defs()
        self._webs()
        nodes = {s: self._lift_block(s) for s in sorted(self.blocks)}
        latches = {s for s, b in self.blocks.items() if b[1][0][1] in LATCH}
        loops = []
        for s, (v, latch, end) in self.prep.items():
            hi = latch if latch in self.blocks else end - 1
            loops.append((hi, v, latch if latch in self.blocks else None, end, nodes[s]))
        for s in latches:
            op = self.blocks[s][1][0]
            if op[1] == "JUMPBACK":
                loops.append((s, self.blocks[s][2][0], s, None, None))
        loops.sort(key=lambda l: (l[0], -l[1]))
        heads = {l[1] for l in loops}
        # jumps through blocks that do nothing
        solid = {}

        def real(t):
            if t not in solid:
                n = nodes[t]
                solid[t] = real(n.term[1]) if not n.stmts and n.term[0] == "go" and t not in latches \
                    and t not in heads and n.term[1] > t else t
            return solid[t]

        for n in nodes.values():
            if n.term[0] != "stop" and n.id not in latches:
                n.term = n.term[:2] + tuple(map(real, n.term[2:])) if n.term[0] == "if" else ("go", real(n.term[1]))
        self.nodes = nodes
        for hi, head, latch, end, prep in loops:
            self._loop(hi, head, latch, None if end is None else real(end), prep, real)
        keep = self._reach(0, lambda t: True)
        body = self._reduce(0, {t for t in keep}, None, None)
        if body and body[-1].op == "ret" and not body[-1].k:
            body.pop()
        self.out.body = body
        self._flatten(body)
        self._declare(body)
        self._scopes(body, len(self.out.params))
        return self.out

    def _succ(self, n):
        return n.term[1:] if n.term[0] == "go" else n.term[2:] if n.term[0] == "if" else ()

    def _reach(self, start, inside):
        seen, todo = {start}, [start]
        while todo:
            for t in self._succ(self.nodes[todo.pop()]):
                if t not in seen and t in self.nodes and inside(t):
                    seen.add(t)
                    todo.append(t)
        return seen

    def _loop(self, hi, head, latch, end, prep, real):
        nodes = self.nodes
        if latch is not None:
            nodes[latch].term = ("stop",)
        lo = nodes[head].pos
        region = self._reach(head, lambda t: lo <= nodes[t].pos <= hi)
        away = [t for m in region for t in self._succ(nodes[m]) if t not in region]
        if end is None:
            nxt = real(hi + 1) if hi + 1 in nodes else None
            end = nxt if nxt in away else max(set(away), key=away.count) if away else None
        flag, others = None, sorted({t for t in away if t != end})
        if others:
            flag = self._flag()
            for m in list(region):
                n = nodes[m]
                for j, t in enumerate(others, 1):
                    if t in self._succ(n):
                        x = _Node(self._fresh(), n.pos, [self._set(flag, N("num", float(j)))],
                                  ("go", end if end is not None else -1))
                        nodes[x.id] = x
                        region.add(x.id)
                        n.term = tuple(x.id if k and u == t and not isinstance(u, N) else u
                                       for k, u in enumerate(n.term))
        stop = end if end is not None else -1 if others else None
        body = self._reduce(head, region, latch, stop)
        for m in region:
            del nodes[m]
        term = ("stop",) if end is None else ("go", end)
        if others:
            chain = others if end is not None else others[:-1]
            term = ("go", end if end is not None else others[-1])
            for j, t in reversed(list(enumerate(chain, 1))):
                c = N("test", None, [N("bin", "==", [self._read(flag), N("num", float(j))])])
                x = _Node(self._fresh(), lo + 1e-3, [], ("if", c, t, term[1]))
                nodes[x.id] = x
                term = ("go", x.id)
        if prep is not None:
            s = prep.stmts[-1]
            op = self.blocks[head][1][0]
            s.a = [[self.defs[op[0], r] for r in range(op[2], op[2] + op[3])], body]
            if flag:
                prep.stmts.insert(-1, self._set(flag, N("nil")))
            prep.term = term
        else:
            stmts = [self._shape(body)]
            if flag:
                stmts.insert(0, self._set(flag, N("nil")))
            nodes[head] = _Node(head, lo, stmts, term)

    def _fresh(self):
        self._id = getattr(self, "_id", -10) - 1
        return self._id

    def _flag(self) -> Var:
        v = Var(-1, self.out)
        v.keep = True
        v.name = "step"
        return v

    @staticmethod
    def _set(v, value) -> N:
        v.defs += 1
        return N("set", [v], [value])

    @staticmethod
    def _read(v) -> N:
        v.uses += 1
        return N("var", v)

    @staticmethod
    def _shape(body) -> N:
        """An endless loop with its exit test written as `while` or `repeat`."""
        if body and body[0].op == "if":
            s = body[0]
            yes, no = s.a
            if len(yes) == 1 and yes[0].op == "break" and not no:
                return N("while", body[1:], [negate(s.k[0])])
            if len(no) == 1 and no[0].op == "break" and len(body) == 1:
                return N("while", yes, [s.k[0]])

        def continues(stmts):
            return any(s.op == "continue" or s.op == "if" and any(map(continues, s.a)) for s in stmts)

        if body and body[-1].op == "if" and not continues(body):
            yes, no = body[-1].a
            if len(yes) == 1 and yes[0].op == "break" and not no:
                return N("repeat", body[:-1], [body[-1].k[0]])
        return N("while", body, [N("true")])

    def _reduce(self, entry, region, latch, stop) -> list[N]:
        """Collapse an acyclic part of the graph into one list of statements."""
        nodes = self.nodes
        preds = defaultdict(list)
        for m in region:
            for t in self._succ(nodes[m]):
                preds[t].append(m)

        def own(t, by):
            """Only reached from `by`, so it can become part of it."""
            return t in region and t != latch and t != stop and len(preds[t]) == 1 and t != by

        def drop(t):
            region.discard(t)
            for u in self._succ(nodes[t]):
                preds[u].remove(t)

        def retarget(n, term):
            for u in self._succ(n):
                preds[u].remove(n.id)
            n.term = term
            for u in self._succ(n):
                preds[u].append(n.id)

        def dead(r, t):
            return (t, r) not in self.live_at

        def tail_value(n):
            """The variable, if the block only computes it and then tests it."""
            if len(n.stmts) == 1 and n.stmts[0].op == "set" and len(n.stmts[0].a) == 1 and n.term[0] == "if":
                v, c = n.stmts[0].a[0], n.term[1].k[0]
                neg = c.op == "un" and c.a == "not"
                c = c.k[0] if neg else c
                if c.op == "var" and c.a is v and not v.cap:
                    return v, not neg
            return None

        def tail(n):
            """The variable the block assigns last and then tests."""
            if n.stmts and n.stmts[-1].op == "set" and len(n.stmts[-1].a) == 1:
                v, c = n.stmts[-1].a[0], n.term[1].k[0]
                neg = c.op == "un" and c.a == "not"
                c = c.k[0] if neg else c
                if c.op == "var" and c.a is v and not v.cap:
                    return v, not neg
            return None

        def settled(n, m):
            """`v = false; if c then` after a test of `v` is `v = c` when only the way `c` fails still reads `v`."""
            before = tail(n) if n.term[0] == "if" else None
            if not before or m.term[0] != "if" or len(m.stmts) != 1:
                return
            v, s, (_, d, t2, f2) = before[0], m.stmts[0], m.term
            c = d.k[0]
            if s.op != "set" or len(s.a) != 1 or s.a[0] is not v or s.k[0].op not in ("true", "false") \
                    or not is_bool(c) or mentions(c, v) or dead(v.reg, t2) == dead(v.reg, f2):
                return
            straight = (s.k[0].op == "true") == dead(v.reg, f2)
            other = n.term[3] if n.term[2] == m.id else n.term[2]
            if other != (f2 if dead(v.reg, t2) else t2):
                return
            s.k = [c if straight else negate(c)]
            x = self._read(v)
            d.k = [x if straight else N("un", "not", [x])]

        def joined(n, m):
            """How conditions of `n` and the block `m` right after it combine, if they do."""
            if m.term[0] != "if" or n.term[0] != "if":
                return None
            _, c, t, f = n.term
            on = t == m.id
            other = f if on else t
            _, d, t2, f2 = m.term
            if other not in (t2, f2) or t2 == f2 or t == f:
                return None
            if not m.stmts:
                return "test", on, other, None
            s = m.stmts[0]
            if len(m.stmts) == 1 and s.op == "set" and len(s.a) == 1 and s.k[0].op in ("true", "false") \
                    and not s.a[0].cap and not mentions(c, s.a[0]) and not mentions(d, s.a[0]) \
                    and dead(s.a[0].reg, other) and not dead(s.a[0].reg, f2 if other == t2 else t2):
                return "range", on, other, None     # `v = true` between the two halves of a condition
            got = tail_value(m)
            if got and not mentions(m.stmts[0].k[0], got[0]):
                v, straight = got
                before = tail(n)
                if before and before[0] is v:       # `v = a and b`, tested once
                    if (on == before[1]) != ((other == t2) == straight):
                        return "both", on, other, got
                elif v.defs > 1 and dead(v.reg, other):     # a single assignment is a local of a nested `if`
                    return "value", on, other, got
            return None

        def combine(n) -> bool:
            for t in n.term[2:]:
                if not own(t, n.id):
                    continue
                m = nodes[t]
                settled(n, m)
                j = joined(n, m)
                if not j:
                    continue
                kind, on, other, got = j
                c = n.term[1].k[0]
                _, d, t2, f2 = m.term
                if kind == "range":
                    self.push(n.stmts, m.stmts[0])
                    kind = "test"
                if kind == "test":
                    # `on`: the second test runs when the first holds
                    if other == f2:
                        e = N("and", None, [c if on else negate(c), d.k[0]])
                        term = (t2, f2)
                    else:
                        e = N("or", None, [negate(c) if on else c, d.k[0]])
                        term = (t2, f2)
                    drop(t)
                    x = N("test", None, [e])
                    retarget(n, ("if", x, *term))
                elif kind == "both":
                    v = got[0]
                    e = N("and" if on == tail(n)[1] else "or", None, [n.stmts.pop().k[0], m.stmts[0].k[0]])
                    v.defs -= 1
                    v.uses -= 1
                    drop(t)
                    self.push(n.stmts, N("set", [v], [e]))
                    retarget(n, ("if", d, t2, f2))
                else:
                    v, straight = got
                    truthy = (other == t2) == straight      # value of `v` that leads to `other`
                    if truthy:
                        e = N("or", None, [negate(c) if on else c, m.stmts[0].k[0]])
                    else:
                        e = N("and", None, [c if on else negate(c), m.stmts[0].k[0]])
                    drop(t)
                    self.push(n.stmts, N("set", [v], [e]))
                    retarget(n, ("if", d, t2, f2))
                return True
            return False

        def waits(n) -> bool:
            """The block before it will take this condition into its own."""
            p = preds[n.id]
            return len(p) == 1 and n.id != entry and p[0] in region and own(n.id, p[0]) \
                and joined(nodes[p[0]], n) is not None

        def step(n) -> bool:
            if n.term[0] == "go":
                t = n.term[1]
                if t == stop:
                    n.stmts.append(N("break"))
                    retarget(n, ("stop",))
                    return True
                if own(t, n.id):
                    m = nodes[t]
                    for s in m.stmts:
                        self.push(n.stmts, s)
                    if m.term[0] == "if":
                        self.absorb(n.stmts, m.term[1])
                    drop(t)
                    retarget(n, m.term)
                    return True
                return False
            if n.term[0] != "if":
                return False
            if combine(n):
                return True
            if waits(n):
                return False
            _, test, t, f = n.term
            c = test.k[0]
            if t == f:
                if effect(c):
                    self.push(n.stmts, N("if", [[], []], [c]))
                else:
                    self._forget(c)
                retarget(n, ("go", t))
                return True

            def ends(x):
                return x == stop or own(x, n.id) and nodes[x].term[0] == "stop"

            def goes(x):
                return nodes[x].term[1] if x != stop and own(x, n.id) and nodes[x].term[0] == "go" \
                    and nodes[x].term[1] != stop else None

            def body(x):
                return [N("break")] if x == stop else nodes[x].stmts

            def settle(c, yes, no, then):
                for x in (yes, no):
                    if x is not None and x != stop:
                        drop(x)
                self._branch(n.stmts, c, body(yes), body(no) if no is not None else [])
                retarget(n, then)
                return True

            if t != stop and goes(t) == f:
                return settle(c, t, None, ("go", f))
            if f != stop and goes(f) == t:
                return settle(negate(c), f, None, ("go", t))
            if goes(t) is not None and goes(t) == goes(f):
                return settle(c, t, f, ("go", goes(t)))
            if ends(t):
                return settle(c, t, None, ("go", f))
            if ends(f):
                if f != stop and goes(t) is not None:
                    return settle(c, t, f, ("go", goes(t)))
                if f == stop or not own(t, n.id):
                    return settle(negate(c), f, None, ("go", t))
            return False

        def finished():
            return len(region - {latch, entry}) == 0 and nodes[entry].term in (("stop",), ("go", latch))

        while True:
            changed = True
            while changed:
                changed = False
                for m in sorted(region, key=lambda m: -nodes[m].pos):
                    if m in region and m != latch:
                        while step(nodes[m]):
                            changed = True
            if finished() or entry == latch:
                break
            if not self._unstick(entry, region, latch, stop, preds, retarget, own):
                self._guards(entry, region, latch, stop)
                break
        out = nodes[entry].stmts
        if nodes[entry].term == ("go", latch) or entry == latch:
            self._trim(out)
        return out

    def _branch(self, out, c, yes, no):
        s = N("if", [yes, no], [c])
        if yes and no and yes[0].op == "set" and len(yes[0].a) == 1:
            v = yes[0].a[0]
            x, y = self._as_value(yes, v), self._as_value(no, v)
            if x and y:
                e = self._choice(c, x[0], y[0])
                if x[1] + y[1] == v.defs or e.op != "ifx":
                    v.defs -= x[1] + y[1] - 1
                    s = N("set", [v], [e])
        self.push(out, s)

    def _forget(self, n):
        if n.op == "var":
            n.a.uses -= 1
        for c in n.k:
            self._forget(c)

    def _trim(self, stmts):
        """`continue` at the end of the loop body says nothing."""
        while stmts and stmts[-1].op == "continue":
            stmts.pop()
        if stmts and stmts[-1].op == "if":
            for b in stmts[-1].a:
                self._trim(b)
            if not stmts[-1].a[0] and stmts[-1].a[1]:
                s = stmts[-1]
                s.k[0], s.a = negate(s.k[0]), [s.a[1], []]

    def _unstick(self, entry, region, latch, stop, preds, retarget, own) -> bool:
        nodes = self.nodes
        order = sorted((m for m in region if m != latch), key=lambda m: nodes[m].pos)
        if latch is not None and len(preds[latch]) > 1:
            for m in order:
                n = nodes[m]
                if n.term[0] == "if" and latch in n.term[2:]:
                    _, test, t, f = n.term
                    yes = t == latch
                    self.push(n.stmts, N("if", [[N("continue")], []], [test.k[0] if yes else negate(test.k[0])]))
                    retarget(n, ("go", f if yes else t))
                    return True
            for m in order[:-1]:
                n = nodes[m]
                if n.term == ("go", latch) and m != entry:
                    n.stmts.append(N("continue"))
                    retarget(n, ("stop",))
                    return True

        def size(stmts):
            total = 0
            for s in stmts:
                total += self._size(s)
            return total

        best = None
        for m in order:
            if len(preds[m]) > 1 and m != stop:
                n = nodes[m]
                z = size(n.stmts) + (self._size(n.term[1]) if n.term[0] == "if" else 0)
                if z <= MAX_COPY and (best is None or (len(self._succ(n)), z) < best[0]):
                    best = (len(self._succ(n)), z), m
        if best and self.copies < MAX_COPIES:
            n = nodes[best[1]]
            for p in preds[n.id][1:]:
                self.copies += 1
                term = n.term if n.term[0] != "if" else ("if", self._clone(n.term[1]), *n.term[2:])
                x = _Node(self._fresh(), n.pos, [self._clone(s) for s in n.stmts], term)
                for r in range(256):
                    if (n.id, r) in self.live_at:
                        self.live_at.add((x.id, r))
                nodes[x.id] = x
                region.add(x.id)
                for u in self._succ(x):
                    preds[u].append(x.id)
                q = nodes[p]
                done = False
                new = []
                for k, u in enumerate(q.term):
                    if k and not isinstance(u, N) and u == n.id and not done:
                        done = True
                        u = x.id
                    new.append(u)
                preds[n.id].remove(p)
                preds[x.id].append(p)
                q.term = tuple(new)
            return True
        return False

    def _size(self, n) -> int:
        if n.op in ("fn", "while", "repeat", "forn", "forg"):
            return 1000
        z = 1 + sum(map(self._size, n.k))
        if n.op == "if":
            z += sum(self._size(s) for b in n.a for s in b)
        return z

    def _clone(self, n) -> N:
        a = n.a
        if n.op == "var":
            a.uses += 1
        elif n.op == "set":
            for v in a:
                v.defs += 1
        elif n.op == "assign":
            for v in assigned(n):
                v.defs += 1
        elif n.op == "if":
            a = [[self._clone(s) for s in b] for b in a]
        elif isinstance(a, list):
            a = list(a)
        k = [self._clone(c) for c in n.k]
        if n.op == "table":
            t = Table(a, k, n.room, n.template)
            t.count = n.count
            return t
        return N(n.op, a, k)

    def _guards(self, entry, region, latch, stop):
        """Last resort for jumps no nesting expresses: run the blocks in order, each only if it is its turn."""
        nodes = self.nodes
        order = sorted((m for m in region if m != latch), key=lambda m: (nodes[m].pos, m))
        indeg = {m: 0 for m in order}
        for m in order:
            for t in self._succ(nodes[m]):
                if t in indeg:
                    indeg[t] += 1
        line, ready = [], [entry]
        while ready:
            m = ready.pop(0)
            line.append(m)
            for t in self._succ(nodes[m]):
                if t in indeg:
                    indeg[t] -= 1
                    if not indeg[t]:
                        ready.append(t)
            ready.sort(key=lambda m: nodes[m].pos)
        if len(line) != len(order):
            raise Unsupported("jumps that form no loop")
        flag = self._flag()
        number = {m: float(j) for j, m in enumerate(line)}

        def go(t):
            if t == stop:
                return [N("break")]
            return [self._set(flag, N("num", number[t] if t != latch else -1.0))]

        out = []
        for m in line:
            n = nodes[m]
            part = list(n.stmts)
            if n.term[0] == "go":
                part += go(n.term[1])
            elif n.term[0] == "if":
                part.append(N("if", [go(n.term[2]), go(n.term[3])], [n.term[1].k[0]]))
            if m == entry:
                out += part
            else:
                out.append(N("if", [part, []], [N("bin", "==", [self._read(flag), N("num", number[m])])]))
        region.intersection_update({entry, latch})
        nodes[entry].stmts = out
        nodes[entry].term = ("go", latch) if latch is not None else ("stop",)

    def _flatten(self, stmts):
        """Write many nested `if`s around the rest of a loop's turn as `continue`s."""
        for s in stmts:
            if s.op in ("while", "forn", "forg"):
                body = s.a if s.op == "while" else s.a[1]
                nest, last = [], body
                while last and last[-1].op == "if" and last[-1].a[0] and not last[-1].a[1]:
                    nest.append((last, last[-1]))
                    last = last[-1].a[0]
                if len(nest) > MAX_NEST:
                    flat = []
                    for inside, i in nest:
                        flat += inside[:-1]
                        flat.append(N("if", [[N("continue")], []], [negate(i.k[0])]))
                    body[:] = flat + last
            for b in blocks_of(s):
                self._flatten(b)

    # -------- where variables are declared

    def _declare(self, body):
        place: dict = {}

        def see(v, path):
            old = place.get(v)
            if old is None:
                place[v] = list(path)
                return
            k = 0
            while k < len(old) and k < len(path) and old[k][0] is path[k][0]:
                if old[k][1] != path[k][1]:
                    k += 1
                    break
                k += 1
            old[k:] = []

        def expr(n, path):
            if n.op == "var":
                see(n.a, path)
            elif n.op == "fn":
                for v, _ in n.a.caps:
                    if v.func is self.out:
                        see(v, path)
            for c in n.k:
                expr(c, path)

        def block(stmts, path):
            path = path + [(stmts, 0)]
            for i, s in enumerate(stmts):
                path[-1] = (stmts, i)
                if s.op == "set":
                    for v in s.a:
                        see(v, path)
                for v in assigned(s):
                    see(v, path)
                if s.op != "repeat":
                    for c in s.k:
                        expr(c, path)
                for b in blocks_of(s):
                    block(b, path)
                if s.op == "repeat":
                    for c in s.k:
                        expr(c, path + [(s.a, len(s.a))])

        block(body, [])
        todo = defaultdict(list)
        for v, path in place.items():
            if v.param or v.loop or v.func is not self.out:
                continue
            stmts, i = path[-1]
            todo[id(stmts)].append((i, v, stmts))
        for l in todo.values():
            stmts = l[0][2]
            here = defaultdict(list)
            for i, v, _ in l:
                here[i].append(v)
            for i in sorted(here, reverse=True):
                new = here[i]
                s = stmts[i] if i < len(stmts) else None
                if s is not None and s.op == "set" and all(v in new for v in s.a):
                    fn = s.k[0].op == "fn" and len(s.a) == 1
                    if fn or not any(mentions(s.k[0], v) for v in s.a):
                        s.op = "local"
                        new = [v for v in new if v not in s.a]
                if new:
                    stmts.insert(i, N("local", new, []))

    def _scopes(self, stmts, outer, until=()):
        """End the scope of short-lived locals with `do` blocks where a function would have too many."""
        own = sum(len(s.a) for s in stmts if s.op == "local")
        if outer + own > MAX_LOCALS:
            last: dict = {}

            def see(n, i):
                if n.op == "var":
                    last[n.a] = i
                elif n.op == "fn":
                    last.update((v, i) for v, _ in n.a.caps)
                elif n.op in ("set", "local"):
                    last.update((v, i) for v in n.a)
                last.update((v, i) for v in assigned(n))
                for c in n.k:
                    see(c, i)
                for b in blocks_of(n):
                    for c in b:
                        see(c, i)

            for i, s in enumerate(stmts):
                see(s, i)
            for c in until:
                see(c, len(stmts))
            decl = [i for i, s in enumerate(stmts) if s.op == "local"]
            most = min(MAX_GROUP, max(MAX_LOCALS - outer, 8) // 2)
            groups, d = [], 0           # [first statement, last statement, locals, next declaration]
            while d < len(decl):
                start = end = decl[d]
                e, n = d, 0
                while e < len(decl) and decl[e] <= end and n <= most:
                    s = stmts[decl[e]]
                    n += len(s.a)
                    end = max([end] + [last[v] for v in s.a])
                    e += 1
                if n > most or end == len(stmts):
                    d += 1              # lives too long: stays where it is
                    continue
                if groups and groups[-1][3] == d and groups[-1][2] + n <= most:
                    groups[-1][1:] = [end, groups[-1][2] + n, e]
                else:
                    groups.append([start, end, n, e])
                d = e
            if groups and groups[0][2] == own:
                groups = []             # one block around everything ends nothing early
            for start, end, n, _ in reversed(groups):
                stmts[start:end + 1] = [N("do", stmts[start:end + 1])]
                own -= n
        for s in stmts:
            for b in blocks_of(s):
                self._scopes(b, outer + own + (len(s.a[0]) if s.op in ("forn", "forg") else 0),
                             s.k if s.op == "repeat" else ())


_LONG = frozenset(("GETGLOBAL SETGLOBAL GETIMPORT GETTABLEKS SETTABLEKS NAMECALL JUMPIFEQ JUMPIFLE JUMPIFLT "
                   "JUMPIFNOTEQ JUMPIFNOTLE JUMPIFNOTLT NEWTABLE SETLIST FORGLOOP LOADKX FASTCALL2 FASTCALL2K "
                   "FASTCALL3 JUMPXEQKNIL JUMPXEQKB JUMPXEQKN JUMPXEQKS GETUDATAKS SETUDATAKS NAMECALLUDATA "
                   "NEWCLASSMEMBER CALLFB CMPPROTO").split())


def lift(chunk: Chunk) -> Func:
    main = chunk.functions[chunk.main]
    ups = []
    for i in range(main.ups):
        v = Var()
        v.name = (main.upnames[i] if i < len(main.upnames) else "") or f"upvalue{i + 1}"
        v.keep = True
        ups.append((v, True))
    return _Lifter(chunk, main, ups).run()
