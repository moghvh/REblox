"""Decompile open-source Luau libraries and check that what comes back does the same: python tests/corpus/run.py

The libraries are fetched at the commits in libraries.json and never stored here. Each file is compiled at both
optimization levels Roblox uses, decompiled, compiled again and compared (see same.py). What comes out must equal
baseline.json: a new difference fails, and so does one that is gone, until `--update` records the change. The compiler
decides what bytecode there is, so the baseline holds for one version of lune.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from reblox.bytecode import decompile
from reblox.check import find_lune

HERE = Path(__file__).parent
BASELINE = HERE / "baseline.json"
LEVELS = "12"


def fetch(folder: Path) -> None:
    """Each library at its commit, in `folder`; one that is there already is only checked."""
    for name, lib in json.loads((HERE / "libraries.json").read_text(encoding="utf-8")).items():
        def git(*args, name=name):
            return subprocess.run(["git", "-C", str(folder / name), *args], check=True, capture_output=True, text=True).stdout.strip()
        if not (folder / name / ".git").exists():
            (folder / name).mkdir(parents=True)
            git("init", "-q")
            git("fetch", "-q", "--depth", "1", lib["url"], lib["commit"])
            git("-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD")
        if git("rev-parse", "HEAD") != lib["commit"] or git("status", "--porcelain"):
            raise SystemExit(f"{folder / name} is not the clean commit {lib['commit']}")


def files(folder: Path) -> dict[str, bytes]:
    """{path: text} of every distinct file; libraries hold copies of each other."""
    out, seen = {}, set()
    for name in json.loads((HERE / "libraries.json").read_text(encoding="utf-8")):
        for p in sorted((folder / name).rglob("*.lua*")):
            if p.suffix in (".lua", ".luau") and p.is_file():
                text = p.read_bytes()
                if len(text) > 200 and text not in seen:
                    seen.add(text)
                    out[p.relative_to(folder).as_posix()] = text
    return out


def work(job: tuple[str, dict[str, bytes]]) -> dict:
    lune, texts = job
    out = {"chunks": 0, "places": 0, "not_compiled": [], "failed": [], "not_checked": [], "differ": [], "shapes": Counter()}
    script = Path(decompile.__file__).with_name("compile.luau")
    with tempfile.TemporaryDirectory(prefix="reblox-corpus-") as tmp:
        names = {f"f{i}": path for i, path in enumerate(texts)}
        for short, path in names.items():
            Path(tmp, short + ".luau").write_bytes(texts[path])
        pairs = {}
        for level in LEVELS:
            subprocess.run([lune, "run", str(script), Path(tmp).as_posix(), level], check=True, capture_output=True)
            for short, path in names.items():
                chunk, key = Path(tmp, f"{short}.{level}.luac"), f"{path} O{level}"
                if not chunk.exists():
                    out["not_compiled"].append(key)
                    continue
                out["chunks"] += 1
                data = chunk.read_bytes()
                ok, text = decompile.decompile_one(data, "raw")
                if ok:
                    pairs[key] = data, text
                    out["shapes"] += shapes(text)
                else:
                    out["failed"].append(f"{key}: {text[:160]}")
        for key, r in decompile.check_sources(pairs, lune, "raw").items():
            if "error" in r:
                out["not_checked"].append(f"{key}: {r['error'][:160]}")
                continue
            out["places"] += r["places"]
            out["differ"] += [f"{key} {'.'.join(map(str, d['path'])) or 'main'} {d['function'] or ''}: {d['why']}" for d in r["differ"]]
    return out


def shapes(text: str) -> Counter:
    """Signs of code no person would write; fewer is better."""
    return Counter(lines=text.count("\n"), long_lines=sum(len(x) > 140 for x in text.split("\n")),
                   list_moves=text.count("table.move({"), exit_flags=text.count("local step"))


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--folder", type=Path, default=Path(tempfile.gettempdir()) / "reblox-corpus", help="where the libraries are kept")
    p.add_argument("--update", action="store_true", help="write what came out to baseline.json")
    p.add_argument("--jobs", type=int, default=os.cpu_count())
    args = p.parse_args()
    lune = find_lune()
    if not lune:
        raise SystemExit("this needs lune, which holds the Luau compiler: https://github.com/lune-org/lune")
    version = subprocess.run([lune, "--version"], check=True, capture_output=True, text=True).stdout.strip()
    old = json.loads(BASELINE.read_text(encoding="utf-8")) if BASELINE.exists() else {}
    if old and not args.update and old["lune"] != version:
        raise SystemExit(f"the baseline was made with {old['lune']}, this is {version}")
    fetch(args.folder)
    texts = files(args.folder)
    parts = [dict(list(texts.items())[i::48]) for i in range(48)]
    new: dict = {"lune": version, "files": len(texts)}
    with ProcessPoolExecutor(args.jobs) as pool:
        for part in pool.map(work, [(lune, part) for part in parts]):
            for k, v in part.items():
                new[k] = new[k] + v if k in new else v
    new = {k: sorted(v) if isinstance(v, list) else dict(sorted(v.items())) if isinstance(v, Counter) else v for k, v in new.items()}
    print(json.dumps({k: len(v) if isinstance(v, list) else v for k, v in new.items()}, indent=1))
    if args.update:
        BASELINE.write_text(json.dumps(new, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        return 0
    wrong = 0
    for k in sorted(new.keys() | old.keys()):
        a, b = old.get(k), new.get(k)
        if a != b:
            wrong += 1
            lists = isinstance(a, list) and isinstance(b, list)
            print(f"{k} changed" if lists else f"{k}: {a} in the baseline, now {b}")
            for x in sorted(set(b) - set(a)) if lists else ():
                print("  new: " + x)
            for x in sorted(set(a) - set(b)) if lists else ():
                print("  gone: " + x)
    print("not as in baseline.json; if every change is meant, run this again with --update" if wrong else "as in baseline.json")
    return bool(wrong)


if __name__ == "__main__":
    sys.exit(main())
