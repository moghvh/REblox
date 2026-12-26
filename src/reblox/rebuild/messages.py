"""Every message between client and server: the remotes in the tree, and how the recovered client code uses them.

Read from decompiled text by pattern, so a remote reached through a computed name shows as unused, not as absent."""
from __future__ import annotations

import re
from collections import defaultdict

REMOTES = {"RemoteEvent", "UnreliableRemoteEvent", "RemoteFunction"}
LOCAL = {"BindableEvent", "BindableFunction"}
SENDS = {"FireServer": "client to server", "InvokeServer": "client to server, answered", "Fire": "inside the client",
         "Invoke": "inside the client, answered"}
TAKES = {"OnClientEvent": "server to client", "OnClientInvoke": "server to client, answered", "Event": "inside the client",
         "OnInvoke": "inside the client, answered"}
KINDS = {"FireServer": {"RemoteEvent", "UnreliableRemoteEvent"}, "OnClientEvent": {"RemoteEvent", "UnreliableRemoteEvent"},
         "InvokeServer": {"RemoteFunction"}, "OnClientInvoke": {"RemoteFunction"}, "Fire": {"BindableEvent"},
         "Event": {"BindableEvent"}, "Invoke": {"BindableFunction"}, "OnInvoke": {"BindableFunction"}}
SEND = re.compile(r":(FireServer|InvokeServer|Fire|Invoke)\(")
TAKE = re.compile(r"\.(OnClientEvent|Event):(?:Connect|Once|ConnectParallel|Wait)\(([^\n]*)")
ANSWER = re.compile(r"\.(OnClientInvoke|OnInvoke) = ([^\n]*)")
ASSIGN = re.compile(r"^[ \t]*(?:local )?([A-Za-z_]\w*) = ([^\n]*[^\n,])$", re.M)     # a comma at the end: a table's field
HELD = re.compile(r"(?<![\w.:])([A-Za-z_]\w*):(?:Connect|Once|ConnectParallel|Wait)\(([^\n]*)")
EVENT = re.compile(r"\.(OnClientEvent|Event)$")
LONG = re.compile(r"\[(=*)\[.*?\]\1\]", re.S)
LAST = re.compile(r'(?:\.([A-Za-z_]\w*)|\["([^"]+)"\]|:(?:WaitForChild|FindFirstChild)\("([^"]+)"[^()]*\))$')


def receiver(text: str, end: int) -> str:
    """The expression that ends at `end`: names, dots and closed brackets, back to the first other character."""
    i, depth = end, 0
    while i and (c := text[i - 1]) != "\n":
        if c in ")]":
            depth += 1
        elif c in "([":
            if not depth:
                break
            depth -= 1
        elif not depth and not (c.isalnum() or c in "_.:"):
            break
        i -= 1
    return text[i:end]


def arguments(text: str, at: int) -> list[str]:
    """The arguments of a call whose bracket opens right before `at`, split at the top level."""
    out, depth, start, i = [], 0, at, at
    while i < len(text):
        c = text[i]
        if c in "\"'`":
            i += 1
            while i < len(text) and text[i] != c:
                i += 2 if text[i] == "\\" else 1
        elif c == "[" and (m := LONG.match(text, i)):
            i = m.end() - 1
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            if not depth:
                break
            depth -= 1
        elif c == "," and not depth:
            out.append(text[start:i])
            start = i + 1
        i += 1
    out.append(text[start:i])
    return [a for a in (" ".join(x.split()) for x in out) if a]


def shape(arg: str) -> str:
    """What an argument is as far as the code shows it: a kind for literals, else the expression itself."""
    if re.fullmatch(r"-?[\d.]+(?:e[+-]?\d+)?|0x[\da-fA-F]+", arg):
        return "number"
    if arg[0] in "\"'`" or LONG.match(arg):
        return "string"
    if arg in ("true", "false") or arg.startswith("not ") or re.search(r" (?:==|~=|<|>|<=|>=) ", arg):
        return "boolean"
    if arg[0] == "{":
        return "table"
    if arg.startswith("function"):
        return "function"
    if m := re.match(r"(Vector3|Vector2|CFrame|Color3|UDim2)\.new\(", arg):
        return m[1]
    return arg if len(arg) <= 60 else arg[:57] + "..."


def last_name(expr: str, assigned: dict[str, set[str]], depth: int = 0) -> str | None:
    """The name of the object an expression ends at, through local variables with one meaning."""
    if m := LAST.search(expr):
        return m[1] or m[2] or m[3]
    if depth < 4 and len(assigned.get(expr, ())) == 1:
        return last_name(next(iter(assigned[expr])), assigned, depth + 1)
    return None


def parameters(handler: str, text: str) -> list[str] | None:
    """The names of what a handler takes, without the types some have."""
    m = re.match(r"function\(", handler)
    if not m and (n := re.match(r"([A-Za-z_]\w*)\)?\s*$", handler)):
        m = re.search(rf"function {n[1]}\(", text)
    return [p.partition(":")[0].strip() for p in arguments(m.string, m.end())] if m else None


def scan(objects: list[tuple[str, str]], sources: dict[str, str]) -> dict:
    """`objects`: (class, path) of every remote and bindable; `sources`: {script path: text}.
    {messages: [{path, class, uses: [{way, script, shape}]}], unresolved: [{way, script, receiver}]}"""
    by_name = defaultdict(list)
    messages = [{"path": p, "class": c, "uses": []} for c, p in objects]
    for m in messages:
        by_name[m["path"].rsplit(".", 1)[-1]].append(m)
    unresolved = []
    for script, text in sources.items():
        assigned = defaultdict(set)
        for m in ASSIGN.finditer(text):
            assigned[m[1]].add(m[2].strip())
        found = [(receiver(text, m.start()), m[1], [shape(a) for a in arguments(text, m.end())], SENDS[m[1]])
                 for m in SEND.finditer(text)]
        found += [(receiver(text, m.start()), m[1], parameters(m[2], text), TAKES[m[1]])
                  for m in (*TAKE.finditer(text), *ANSWER.finditer(text))]
        for m in HELD.finditer(text):       # local event = remote.OnClientEvent, then event:Connect(...)
            held = next(iter(assigned[m[1]])) if len(assigned.get(m[1], ())) == 1 else ""
            if e := EVENT.search(held):
                found.append((receiver(held, e.start()), e[1], parameters(m[2], text), TAKES[e[1]]))
        for who, word, args, way in found:
            # a game's own signal classes also have :Fire, so only a remote call that leads nowhere is worth a line
            hit = [m for m in by_name.get(last_name(who, assigned) or who, ()) if m["class"] in KINDS[word]]
            hit = [m for m in hit if m["path"].startswith(script + ".")] or hit
            for m in hit:       # several of one name: the text does not say which
                m["uses"].append({"way": way, "script": script, "shape": args} | ({"one_of": len(hit)} if len(hit) > 1 else {}))
            if not hit and word in ("FireServer", "InvokeServer", "OnClientEvent", "OnClientInvoke"):
                unresolved.append({"way": way, "script": script, "receiver": who[-80:]})
    return {"messages": messages, "unresolved": unresolved}


def shapes(message: dict, way: str) -> list[str]:
    """The distinct argument lists of one direction, most used first."""
    seen = defaultdict(int)
    for u in message["uses"]:
        if u["way"].startswith(way):
            text = "(" + ", ".join(u["shape"]) + ")" if u["shape"] is not None else "(not seen)"
            seen[text + (f", or one of {u['one_of'] - 1} others with this name" if "one_of" in u else "")] += 1
    return sorted(seen, key=lambda s: -seen[s])
