"""Statement lists with less in them that do the same, and which calls give exactly one value."""
from __future__ import annotations

from .lift import OPEN, Func, N, Var, blocks_of

CONSTANT = frozenset(("nil", "true", "false", "num", "str"))
LOOPS = frozenset(("while", "repeat", "forn", "forg"))
MAX_JOINED = 8              # names in one bare `local`
MIN_ASSIGNED = 3            # so many constants in a row become one assignment
MAX_CHAIN = 100             # the compiler allows a limited depth, and every `elseif` counts

# library functions that return one value whatever they are given
_ONE = {library.encode(): frozenset(names.encode().split()) for library, names in {
    "math": "abs acos asin atan atan2 ceil clamp cos cosh deg exp floor fmod isfinite isinf isnan ldexp lerp log log10 map max "
            "min noise pow rad random round sign sin sinh sqrt tan tanh",
    "bit32": "arshift band bnot bor btest bxor byteswap countlz countrz extract lrotate lshift replace rrotate rshift",
    "string": "char format len lower pack packsize rep reverse split sub upper",
    "table": "clone concat create find freeze isfrozen pack",
    "vector": "abs angle ceil clamp create cross dot floor lerp magnitude max min normalize sign",
    "os": "clock time",
    "coroutine": "create status wrap",
    "buffer": "create fromstring len readf32 readf64 readi16 readi32 readi8 readstring readu16 readu32 readu8 tostring",
}.items()}
_ONE_GLOBAL = frozenset(b"getmetatable newproxy rawequal rawget rawlen rawset setmetatable tonumber tostring type typeof".split())
_ENGINE = frozenset(b"""BrickColor CFrame Color3 ColorSequence ColorSequenceKeypoint DateTime Instance NumberRange NumberSequence
    NumberSequenceKeypoint PhysicalProperties Ray Rect Region3 TweenInfo UDim UDim2 Vector2 Vector3""".split())


def is_open(e: N) -> bool:
    """As many values as there are."""
    return e.op in ("call", "va") and e.a == OPEN or e.op == "mcall" and e.a[1] == OPEN


def is_bare(s: N) -> bool:
    """`local x`, for a variable that gets its value later."""
    return s.op == "local" and (not s.k or len(s.a) == 1 and s.k[0].op == "nil" and s.a[0].defs > 1)


def _leaves(b: list[N]) -> bool:
    if not b:
        return False
    s = b[-1]
    return s.op in ("ret", "break", "continue") or s.op == "do" and _leaves(s.a) \
        or s.op == "if" and _leaves(s.a[0]) and _leaves(s.a[1])


def _statements(b: list[N]):
    """Every statement of a list and of the blocks in it, without those of the functions made there."""
    for s in b:
        yield s
        for c in blocks_of(s):
            yield from _statements(c)


def _expressions(e: N):
    yield e
    for c in e.k:
        yield from _expressions(c)


# ------------------------------------------------------------------ calls

def gives_one(path: tuple[bytes, ...]) -> bool:
    """Whether a function of Luau or the engine returns exactly one value whenever it returns."""
    if len(path) == 1:
        return path[0] in _ONE_GLOBAL
    if len(path) != 2:
        return False
    library, name = path
    return name in _ONE.get(library, ()) or library in _ENGINE and (name == b"new" or name.startswith(b"from"))


class Single:
    """Which calls of a script give exactly one value, so that nothing has to cut them down to one."""

    def __init__(self, main: Func, names: set):
        self.written: set[bytes] = set()                                # globals the script sets
        self.swapped = not names.isdisjoint(("getfenv", "setfenv"))     # any global may be another one
        self._scan(main)

    def _scan(self, f: Func) -> None:
        for s in _statements(f.body):
            if s.op == "setg":
                self.written.add(s.a)
            elif s.op == "assign":
                self.written.update(a for op, a, _ in s.a if op == "setg")
            for k in s.k:
                for e in _expressions(k):
                    if e.op == "fn":
                        self._scan(e.a)

    def gives(self, c: N) -> bool:
        """A local function that returns one value on every path is left out: the bytecode of a call of it shows no
        reason, and `same.py` would take the missing parentheses for a difference."""
        return c.op == "call" and c.k[0].op == "import" and not self.swapped and c.k[0].a[0] not in self.written \
            and gives_one(tuple(c.k[0].a))


# ------------------------------------------------------------------ statements

def tidy(stmts: list[N], bare: dict[Var, int]) -> list[N]:
    """`bare`: a number for the bare declaration of each variable, over all the lists seen so far."""
    number = len(bare)
    out: list[N] = []
    for s in _unflagged(stmts):
        if not is_bare(s):
            out.append(s)
            continue
        bare.update(dict.fromkeys(s.a, number))
        if out and is_bare(out[-1]) and len(out[-1].a) + len(s.a) <= MAX_JOINED:
            out[-1] = N("local", [*out[-1].a, *s.a])
        else:
            out.append(s)
    return _chained(_assigned(out, bare))


def _unflagged(stmts: list[N]) -> list[N]:
    """`for .. x = a step = 1 break .. end if step ~= 1 then x = K end`: `x = K` in front of the loop, and no flag."""
    out: list[N] = []
    for s in stmts:
        found = _flag(out[-1], s) if out else None
        start = found and next((q for q in out if q.op in ("set", "local") and q.a == [found[0]]), None)
        if not start:
            out.append(s)
            continue
        _, x, block, at = found
        del block[at]
        out.remove(start)
        loop = out.pop()
        default = N("set", [x], s.a[0][0].k)
        # `local x` that only this loop fills can take the value itself
        born = next((i for i, q in enumerate(out) if is_bare(q) and q.a == [x]), None)
        if born is not None and not any(_mentions(q, x) for q in out[born + 1:]):
            del out[born]
            default.op = "local"
        out += [default, loop]
    return out


def _flag(loop: N, after: N) -> tuple[Var, Var, list[N], int] | None:
    """(the flag, the variable, the block that sets both, where in it) if the flag says nothing but whether `x` was set."""
    if loop.op not in LOOPS or after.op != "if" or after.a[1] or len(after.a[0]) != 1:
        return None
    test, default = after.k[0], after.a[0][0]
    if test.op != "bin" or test.a != "~=" or test.k[0].op != "var" or test.k[1].op != "num" \
            or default.op != "set" or len(default.a) != 1 or not default.k or default.k[0].op not in CONSTANT:
        return None
    flag, x = test.k[0].a, default.a[0]
    if not (flag.keep and flag.reg == -1 and flag.uses == 1) or x.cap or x.param or x.loop:
        return None
    body = loop.a[1] if loop.op in ("forn", "forg") else loop.a
    inside = list(_statements(body))
    for k in (*loop.k, *(k for s in inside for k in s.k)):
        if any(e.op == "var" and e.a in (x, flag) or e.op == "fn" and any(v in (x, flag) for v, _ in e.a.caps)
               for e in _expressions(k)):
            return None
    writes = [v for s in inside if s.op in ("set", "local", "assign") and s.k
              for v in (s.a if s.op != "assign" else [a for op, a, _ in s.a if op == "set"]) if v in (x, flag)]
    if sorted(writes, key=lambda v: v is flag) != [x, flag]:
        return None

    def exits(b):
        for i, s in enumerate(b):
            if s.op == "set" and s.a == [flag] and s.k:
                yield b, i
            for c in blocks_of(s):
                yield from exits(c)
    b, i = next(exits(body), (None, 0))
    if b is None or not (i and b[i - 1].op == "set" and b[i - 1].a == [x] and i + 1 < len(b) and b[i + 1].op == "break"
                         and b[i].k[0].op == "num" and b[i].k[0].a == test.k[1].a):
        return None
    return flag, x, b, i


def _mentions(s: N, v: Var) -> bool:
    """Whether a statement or anything in it reads or writes the variable."""
    for q in _statements([s]):
        if q.op in ("set", "local") and v in q.a or q.op == "assign" and any(a is v for op, a, _ in q.a if op == "set"):
            return True
        for k in q.k:
            for e in _expressions(k):
                if e.op == "var" and e.a is v or e.op == "fn" and any(c is v for c, _ in e.a.caps):
                    return True
    return False


def _assigned(stmts: list[N], bare: dict[Var, int]) -> list[N]:
    """`a = 0 b = nil c = nil`, which a call that the compiler copied leaves behind, as one assignment."""
    def simple(e):
        return e.op in CONSTANT or e.op in ("var", "up") or e.op == "field" and simple(e.k[0])

    out, run = [], []

    def close():
        if len(run) >= MIN_ASSIGNED:
            out.append(N("assign", [("set", s.a[0], 0) for s in run], [s.k[0] for s in run]))
        else:
            out.extend(run)
        run.clear()

    for s in stmts:
        fits = s.op == "set" and len(s.a) == 1 and s.k and simple(s.k[0]) and not s.a[0].cap and s.a[0] in bare
        if not fits or run and (bare[s.a[0]] != bare[run[0].a[0]] or any(
                s.a[0] is r.a[0] or any(e.op == "var" and e.a is r.a[0] for e in _expressions(s.k[0])) for r in run)):
            close()
        (run if fits else out).append(s)
    close()
    return out


def _chained(stmts: list[N]) -> list[N]:
    """Tests in a row of one value against constants, each of which leaves: `elseif`."""
    def same(a, b):
        if a.op != b.op or len(a.k) != len(b.k):
            return False
        if a.op in ("var", "up"):
            mine, other = (a.a, b.a) if a.op == "var" else (a.a[0], b.a[0])
            return mine is other
        return a.op in ("import", "field", "global", "index", "bin", "un", "num", "str", "call", "mcall") and a.a == b.a and all(map(same, a.k, b.k))

    def tested(s):
        """The value compared, for an `if` that leaves."""
        c = s.k[0] if s.op == "if" and _leaves(s.a[0]) else None
        return c.k[0] if c is not None and c.op == "bin" and c.a == "==" and c.k[1].op in CONSTANT else None

    out, at = [], 0
    while at < len(stmts):
        value, end = tested(stmts[at]), at + 1
        while value is not None and not stmts[end - 1].a[1] and end < len(stmts) and end - at < MAX_CHAIN \
                and (other := tested(stmts[end])) is not None and same(value, other):
            end += 1
        s = stmts[end - 1]
        for before in reversed(stmts[at:end - 1]):
            s = N("if", [before.a[0], [s]], before.k)
        out.append(s)
        at = end
    return out
