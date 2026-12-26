"""Write an empty Studio project around a rebuilt client: how to start it, a server stand-in, and probes to question it."""
from __future__ import annotations

import os
import shutil

TEMPLATE = os.path.join(os.path.dirname(__file__), "template")


def scaffold(out: str) -> tuple[list[str], list[str]]:
    """Copies what is not there yet; returns the files written and those left alone."""
    new, kept = [], []
    for d, _, files in os.walk(TEMPLATE):
        for n in sorted(files):
            rel = os.path.relpath(os.path.join(d, n), TEMPLATE)
            to = os.path.join(out, rel)
            if os.path.exists(to):
                kept.append(rel)
                continue
            os.makedirs(os.path.dirname(to), exist_ok=True)
            shutil.copyfile(os.path.join(d, n), to)
            new.append(rel)
    for folder in ("recovered", "world", "screens"):
        os.makedirs(os.path.join(out, folder), exist_ok=True)
    return new, kept


def cli_engine_scaffold(args) -> int:
    if not args.out:
        print("error: --out DIR is needed")
        return 2
    new, kept = scaffold(args.out)
    print(f"{len(new)} files written to {args.out}" + (f", {len(kept)} already there and left alone" if kept else ""))
    print("next: `engine rebuild ... --out DIR/recovered`, `engine export` into DIR/world and DIR/screens, "
          "fill the parts marked GAME, then `rojo build DIR --output place.rbxl`")
    return 0
