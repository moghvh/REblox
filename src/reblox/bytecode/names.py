"""Names for variables, read off what the code does with them. Shipped bytecode has no names of locals or parameters.

`said` looks at one value. `infer` looks at the whole script first: which parameters are `self`, under which key a
variable is stored. Each rule was measured on open-source libraries, whose real names are known; one that is often wrong
is left out, because a misleading name is worse than `v1`.
"""
from __future__ import annotations

import re
from collections import defaultdict

from .lift import Func, N, Var, blocks_of

KEYWORDS = frozenset("and break do else elseif end false for function if in local nil not or repeat return then true "
                     "until while".split())
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
CHILD = frozenset("WaitForChild FindFirstChild FindFirstChildOfClass FindFirstChildWhichIsA GetService "
                  "FindFirstAncestor".split())
# a guess that says little: any better one may take its place
WEAK = frozenset(("", "object", "Parent", "default"))
# functions of a class that take no `self`, whatever their first parameter looks like
STATIC = frozenset(b"""new New create is Is from fromTable extend getDerivedStateFromProps getDerivedStateFromError
    __eq __add __sub __mul __div __mod __pow __idiv __lt __le __concat""".split())
# keys too common to say what is stored under them
COMMON = frozenset("""value Value type key ref child children parent Parent next sibling return_ name Name text fn id data
    prop props actual expected message error row index current default""".split())
SIGNALS = {**dict.fromkeys("Heartbeat RenderStepped PreSimulation PostSimulation PreRender PreAnimation".split(), ("dt",)),
           **dict.fromkeys(("InputBegan", "InputEnded", "InputChanged"), ("input", "gameProcessed")),
           **dict.fromkeys(("PlayerAdded", "PlayerRemoving", "OnServerEvent"), ("player",)),
           **dict.fromkeys(("CharacterAdded", "CharacterRemoving"), ("character",)),
           **dict.fromkeys(("ChildAdded", "ChildRemoved"), ("child",)),
           **dict.fromkeys(("DescendantAdded", "DescendantRemoving"), ("descendant",)),
           **dict.fromkeys(("Touched", "TouchEnded"), ("hit",)),
           "Stepped": ("time", "dt"), "AttributeChanged": ("attribute",), "Chatted": ("message",),
           "FocusLost": ("enterPressed", "input"), "AncestryChanged": ("child", "parent")}


def usable(s: str) -> str:
    return s if len(s) < 40 and IDENT.match(s) and s not in KEYWORDS and s != "_" else ""


def _module(path: str) -> str:
    """The module a `require("./a/b-c.luau")` names: bC."""
    parts = [p for p in re.split(r"[/\\]", path) if p.strip(".") and p != "@self"]
    if len(parts) > 1 and parts[-1].split(".")[0] == "init":
        parts.pop()
    last = re.sub(r"\.luau?$", "", parts[-1].lstrip("@")) if parts else ""
    return usable(re.sub(r"[^A-Za-z0-9_]+(\w?)", lambda m: m[1].upper(), last))


def said(e: N) -> str:
    """What the value itself says the variable is."""
    s = b""
    if e.op == "mcall":
        name = e.a[0]
        if name.decode("latin-1") in CHILD and len(e.k) > 1 and e.k[1].op == "str":
            s = e.k[1].a
        elif name == b"extend" and len(e.k) > 1 and e.k[1].op == "str":       # a component class
            s = e.k[1].a
        elif name.startswith(b"Get") and len(name) > 3:
            s = name[3:4].lower() + name[4:]
        elif name in (b"Clone", b"clone"):
            return said(e.k[0])
        elif name in (b"Connect", b"Once"):
            s = b"connection"
    elif e.op == "field":
        s = e.a
        if s == b"default" and _calls(e.k[0], b"require"):          # what a module exports by default is the module
            return said(e.k[0]) if said(e.k[0]) not in WEAK else "default"
    elif e.op == "import" and len(e.a) > 1:
        s = e.a[-1]
    elif e.op == "fn":
        s = e.a.name or b""
        s = s if isinstance(s, bytes) else s.encode()
    elif e.op == "call" and e.k[0].op == "import":
        path = e.k[0].a
        if path == (b"require",) and len(e.k) > 1:
            return _module(e.k[1].a.decode("latin-1")) if e.k[1].op == "str" else said(e.k[1])
        if path == (b"Instance", b"new") and len(e.k) > 1 and e.k[1].op == "str":
            s = e.k[1].a[:1].lower() + e.k[1].a[1:]
        elif path == (b"setmetatable",):
            s = b"object"
    elif e.op in ("or", "and"):
        return said(e.k[0 if e.op == "or" else 1])
    return usable(re.sub(r"[^A-Za-z0-9_]", "", s.decode("latin-1")))


def _calls(e: N, *path: bytes) -> bool:
    return e.op == "call" and e.k[0].op == "import" and e.k[0].a == path


def _var(e: N) -> Var | None:
    return e.a if e.op == "var" else e.a[0] if e.op == "up" else None


class _Seen:
    """What a script does with each variable."""

    def __init__(self, main: Func):
        self.value: dict[Var, N] = {}                       # what a variable is set to first
        self.functions: list[tuple[Var, bytes, Func]] = []  # `function X.name() end`
        self.methods = defaultdict(set)                     # {X: names of the functions in it}
        self.classes: set[Var] = set()                      # tables whose functions get `self`
        self.extended: set[Var] = set()                     # components: every function in them does
        self.keys = defaultdict(set)                        # {variable: keys of table constructors that hold it}
        self.fields = defaultdict(set)                      # {variable: fields it is stored in}
        self.used: set[Var] = set()                         # variables whose fields or methods are used
        self.called = defaultdict(set)                      # {variable: methods called on it}
        self.dotted: set[tuple] = set()                     # (X, name) of `X.name(...)`
        self.signals: list[tuple[str, N]] = []
        self.tries: list[Var] = []
        self.block(main.body)

    def block(self, stmts: list[N]) -> None:
        for s in stmts:
            if s.op in ("set", "local") and s.k:
                e = s.k[0]
                if len(s.a) == 1:
                    self.value.setdefault(s.a[0], e)
                if e.op == "mcall" and e.a[0] == b"extend":
                    self.extended.add(s.a[0])
                if _calls(e, b"pcall") or _calls(e, b"xpcall"):
                    self.tries.append(s.a[0])
            elif s.op == "setf":
                self.stored(s)
            for e in s.k:
                self.expr(e)
            for b in blocks_of(s):
                self.block(b)

    def stored(self, s: N) -> None:
        into, value = _var(s.k[0]), _var(s.k[1])
        if value is not None:
            self.fields[value].add(s.a)
            if s.a == b"__index":
                self.classes.add(value)
        if into is not None:
            self.used.add(into)
            if s.k[1].op == "fn":
                self.methods[into].add(s.a)
                name = s.k[1].a.name or b""
                if (name if isinstance(name, bytes) else name.encode()) == s.a:
                    self.functions.append((into, s.a, s.k[1].a))

    def expr(self, e: N) -> None:
        if e.op == "table":
            k = 0
            for tag in e.a:
                v = _var(e.k[k])
                k += 2 if tag is ... else 1
                if v is not None and isinstance(tag, bytes):
                    self.keys[v].add(tag)
                    if tag == b"__index":
                        self.classes.add(v)
        elif e.op in ("field", "mcall"):
            v = _var(e.k[0])
            if v is not None:
                self.used.add(v)
                if e.op == "mcall":
                    self.called[v].add(e.a[0])
            if e.op == "mcall" and e.a[0] in (b"Connect", b"Once") and len(e.k) > 1:
                at = e.k[0]
                name = at.a if at.op == "field" else at.a[-1] if at.op == "import" else b""
                self.signals.append((name.decode("latin-1"), e.k[1]))
        elif e.op == "call":
            f = e.k[0]
            if f.op == "field" and _var(f.k[0]) is not None:
                self.dotted.add((_var(f.k[0]), f.a))
            if _calls(e, b"setmetatable") and len(e.k) > 2 and _var(e.k[2]) is not None:
                self.classes.add(_var(e.k[2]))
        elif e.op == "fn":
            self.block(e.a.body)
        for c in e.k:
            self.expr(c)


def _key(seen: _Seen, v: Var) -> str:
    """The one key a variable is stored under in table constructors: `{ speed = p1 }`."""
    keys = {k.lstrip(b"_") for k in seen.keys[v]}
    if len(keys) != 1 or len(keys | {k.lstrip(b"_") for k in seen.fields.get(v, ())}) != 1:
        return ""
    s = usable(keys.pop().decode("latin-1"))
    return "" if s in COMMON else s.lower() if s.isupper() else s[:1].lower() + s[1:]


def infer(main: Func) -> None:
    """Name the variables the whole script tells something about; the others stay without."""
    seen = _Seen(main)
    colon = {name for names in seen.called.values() for name in names}
    for x, name, f in seen.functions:
        if not f.params or f.params[0].name or name in STATIC or (x, name) in seen.dotted:
            continue
        p = f.params[0]
        if x in seen.extended or p in seen.used and (
                x in seen.classes or name in colon or seen.called.get(p, set()) & seen.methods[x]):
            p.name = "self"
    for v, e in seen.value.items():
        if not v.name and _calls(e, b"setmetatable") and len(e.k) > 2 and _var(e.k[2]) in seen.classes \
                and any(_var(e.k[2]) is x for x, *_ in seen.functions):
            v.name = "self"
    for v in list(seen.keys):
        if not v.name and (v not in seen.value or said(seen.value[v]) in WEAK):
            v.name = _key(seen, v) or v.name
    for signal, f in seen.signals:
        f = f if f.op == "fn" else seen.value.get(_var(f))
        if f is not None and f.op == "fn":
            for p, name in zip(f.a.params, SIGNALS.get(signal, ())):
                p.name = p.name or name
    for v in seen.tries:
        v.name = v.name or "ok"
