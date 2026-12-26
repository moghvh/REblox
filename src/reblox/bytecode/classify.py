"""Bucket chunks by string-table markers. Markers are data, supplied by the caller."""
from __future__ import annotations

from typing import Iterable

# Generic Roblox engine / common-library identifiers (not game logic).
ENGINE_MARKERS = [
    "jsdotlua", "LuauPolyfill", "CorePackages", "Foundation", "CoreScriptsCommon",
    "RobloxReplicatedStorage", "RobloxGui", "CoreGui", "CrossExperience", "TestEZ",
    "__esModule", "_Index", "node_modules", "Rodux", "Roact", "Cryo", "GetFastFlag",
    "DefineFastFlag", "Telemetry",
]
# roblox-ts compiler output signature
TS_MARKERS = ["TS.import", "rbxts_include", "_G[script]"]


def _hits(strings: Iterable[str], markers: Iterable[str]) -> list[str]:
    ss = list(strings)
    joined = " ".join(ss)
    return [m for m in markers if m in joined]


def framework(strings: Iterable[str]) -> str:
    return "roblox-ts" if _hits(strings, TS_MARKERS) else ""


def classify(infos, markers: dict[str, list[str]] | None = None,
             engine_markers: list[str] | None = None) -> dict[str, dict]:
    """{header_hash: {bucket, markers, framework}}.

    Caller buckets (most marker hits wins) take priority; otherwise any engine marker gives
    "engine"; otherwise "game" (no known marker -> candidate game-own code).
    """
    markers = markers or {}
    eng = ENGINE_MARKERS if engine_markers is None else engine_markers
    out: dict[str, dict] = {}
    for ci in infos:
        best, best_hits = None, []
        for bucket, ms in markers.items():
            h = _hits(ci.strings, ms)
            if len(h) > len(best_hits):
                best, best_hits = bucket, h
        if best is None:
            eh = _hits(ci.strings, eng)
            best, best_hits = ("engine", eh) if eh else ("game", [])
        out[ci.header_hash] = {"bucket": best, "markers": best_hits,
                               "framework": framework(ci.strings)}
    return out


def cli_classify(args) -> int:
    """args: out, json, source/pid/name + optional markers (JSON file {bucket:[str]}).

    Uses out/chunks.jsonl when present, else scans the source.
    """
    import json
    import os
    from .chunks import find_chunks, load_index
    out = getattr(args, "out", None) or "."
    jl = os.path.join(out, "chunks.jsonl")
    if os.path.isfile(jl):
        infos = load_index(jl)
    else:
        from .chunks import _open
        try:
            infos = find_chunks(_open(args))
        except (LookupError, OSError, ValueError) as e:
            print(f"error: {e}")
            return 2
    mk = {}
    if getattr(args, "markers", None):
        with open(args.markers, encoding="utf-8") as f:
            mk = json.load(f)
    res = classify(infos, mk)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "classify.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1)
    if getattr(args, "json", False):
        print(json.dumps(res))
    else:
        from collections import Counter
        for b, n in Counter(v["bucket"] for v in res.values()).most_common():
            print(f"{n:6d}  {b}")
    return 0
