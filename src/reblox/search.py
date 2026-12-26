"""Search the output of `dump`: script source and asset records. Reads files only."""
from __future__ import annotations

import json
import os
import re
import sys

LINE_LIMIT = 240


def script_files(root: str, only: str | None = None) -> list[str]:
    """Paths of dumped scripts relative to `root`, sorted, optionally containing `only`."""
    found = []
    for folder, _, names in os.walk(root):
        for n in names:
            if n.endswith(".luau"):
                rel = os.path.relpath(os.path.join(folder, n), root).replace(os.sep, "/")
                if not only or only.lower() in rel.lower():
                    found.append(rel)
    return sorted(found)


def search_scripts(root: str, pattern: re.Pattern, only: str | None = None, limit: int = 100) -> dict:
    """First `limit` matching lines, with exact totals over every searched file."""
    files = script_files(root, only)
    hits, total, matched = [], 0, 0
    for rel in files:
        with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as f:
            before = total
            for number, line in enumerate(f, 1):
                m = pattern.search(line)
                if not m:
                    continue
                total += 1
                if len(hits) < limit:
                    # Long lines are cut around the match, so the match itself is always visible.
                    start = max(0, m.start() - LINE_LIMIT // 2)
                    hits.append({"file": rel, "line": number, "text": line[start:start + LINE_LIMIT].strip()})
            matched += total > before
    return {"files_searched": len(files), "files_matched": matched, "matches": total, "shown": len(hits), "hits": hits}


def find_asset(path: str, asset_id: int) -> dict | None:
    with open(path, encoding="utf-8") as f:
        for line in f:
            record = json.loads(line)
            if record["id"] == asset_id:
                return record
    return None


def not_current(folder: str, stage: str = "scripts") -> str | None:
    """Why a project's `stage` files under `folder` must not be used as current; None when they may be, also for a
    plain dump folder, which keeps no records."""
    d = os.path.abspath(folder)
    if os.path.basename(d) == "held":
        d, stage = os.path.dirname(d), "held"
    places, name = os.path.split(d)
    if not (name.isdigit() and os.path.basename(places) == "places" and os.path.isfile(os.path.join(d, "evidence.jsonl"))):
        return None
    from .project.model import Place, Project
    return Place(Project(os.path.dirname(places)), int(name)).unusable(stage)


def stale_message(folder: str, why: str) -> str:
    return (f"the scripts in {folder} are not of the current capture ({why}); run `capture --project DIR --place ID` "
            "again, `status` shows the stage")


def cli_search(args) -> int:
    root = os.path.join(args.dump, "scripts")
    if not os.path.isdir(root):
        print(f"error: no scripts directory in {args.dump}; run `dump` first", file=sys.stderr)
        return 2
    if not args.text or args.limit < 1:
        print("error: --text must not be empty and --limit must be at least 1", file=sys.stderr)
        return 2
    try:
        pattern = re.compile(args.text if args.regex else re.escape(args.text), re.IGNORECASE if args.ignore_case else 0)
    except re.error as e:
        print(f"error: bad --regex pattern: {e}", file=sys.stderr)
        return 2
    try:
        if why := not_current(args.dump):
            print(f"error: {stale_message(args.dump, why)}", file=sys.stderr)
            return 2
        result = search_scripts(root, pattern, args.file, args.limit)
        assets = os.path.join(args.dump, "assets.jsonl")
        if not os.path.isfile(assets):  # a project's place keeps them in the folder of their stage
            assets = os.path.join(args.dump, "assets", "assets.jsonl")
        if args.text.isascii() and args.text.isdigit() and os.path.isfile(assets):
            if why := not_current(args.dump, "assets"):
                print(f"note: asset records not searched: {why}", file=sys.stderr)
            else:
                result["asset"] = find_asset(assets, int(args.text))
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # game text may not fit the console code page
    if args.json:
        print(json.dumps(result))
    else:
        for h in result["hits"]:
            print(f"{h['file']}:{h['line']}: {h['text']}")
        if result.get("asset"):
            print("asset " + json.dumps(result["asset"]))
        print(f"{result['matches']} matches in {result['files_matched']} of {result['files_searched']} scripts, "
              f"{result['shown']} shown", file=sys.stderr)
    return 0 if result["matches"] or result.get("asset") else 1
