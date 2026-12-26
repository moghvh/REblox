"""Generic harvesting of tagged blocks and JSON string templates from memory. No tag is baked in."""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from typing import Iterable

from ..bytecode.chunks import iter_windows
from ..proc.source import MemorySource

_OPEN = re.compile(rb"<([A-Z][A-Za-z0-9_]{2,24})[ >]")


def tag_census(src: MemorySource, types: Iterable[int] | None = None,
               max_block: int = 32768) -> dict[str, int]:
    """{tag: count} of open tags that have a matching close tag within max_block bytes."""
    cnt: Counter = Counter()
    for _addr, data, owned in iter_windows(src, types, overlap=max_block + 64):
        for m in _OPEN.finditer(data):
            if m.start() >= owned:
                break
            if data.find(b"</" + m.group(1) + b">", m.end(), m.end() + max_block) != -1:
                cnt[m.group(1).decode()] += 1
    return dict(cnt)


def harvest_blocks(src: MemorySource, tag: str, types: Iterable[int] | None = None,
                   max_block: int = 16384, id_attr: str | None = "id") -> list[str]:
    """Complete <tag ...>...</tag> blocks, deduped.

    Dedup key is the id_attr value when present (the longest copy wins), else the exact text.
    Order is first-seen. Blocks that are not valid UTF-8 are skipped.
    """
    op, cl = b"<" + tag.encode(), b"</" + tag.encode() + b">"
    idre = re.compile(r'<' + re.escape(tag) + r'\s[^>]*?\b' + re.escape(id_attr) + r'="([^"]*)"') \
        if id_attr else None
    seen: dict[str, str] = {}
    for _addr, data, owned in iter_windows(src, types, overlap=max_block + len(cl) + 64):
        s = 0
        while True:
            i = data.find(op, s)
            if i == -1 or i >= owned:
                break
            nxt = data[i + len(op):i + len(op) + 1]
            if nxt not in (b" ", b">", b"\n", b"\t", b"/"):
                s = i + 1
                continue
            j = data.find(cl, i)
            if j == -1 or j - i > max_block:
                s = i + 1
                continue
            try:
                blk = data[i:j + len(cl)].decode("utf-8")
            except UnicodeDecodeError:
                s = i + 1
                continue
            m = idre.match(blk) if idre else None
            key = ("id:" + m.group(1)) if m else ("txt:" + blk)
            if key not in seen or len(blk) > len(seen[key]):
                seen[key] = blk
            s = j + len(cl)
    return list(seen.values())


def harvest_json_templates(src: MemorySource, key: str = '"source"',
                           types: Iterable[int] | None = None, max_len: int = 400) -> list[str]:
    """Unique unescaped string values following `key:` (e.g. localization "source" entries)."""
    rx = re.compile(re.escape(key.encode()) + rb'\s*:\s*"((?:[^"\\]|\\.){1,%d})"' % max_len)
    found: set[str] = set()
    for _addr, data, owned in iter_windows(src, types, overlap=max_len + len(key) + 64):
        for m in rx.finditer(data):
            if m.start() >= owned:
                break
            raw = m.group(1)
            try:
                text = json.loads((b'"' + raw + b'"').decode("utf-8"))
                found.add(text.encode("utf-8", "replace").decode("utf-8"))   # half an emoji cannot be written
            except ValueError:
                try:
                    found.add(raw.decode("utf-8"))
                except UnicodeDecodeError:
                    pass
    return sorted(found)


def _h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:16]


def write_assets(out_dir: str, blocks: dict[str, list[str]] | None = None,
                 templates: list[str] | None = None, census: dict[str, int] | None = None) -> str:
    """Write out_dir/assets/<kind>/<hash>.* and out_dir/assets/index.json. Returns index path.

    blocks: {tag: [block text]} -> assets/<tag>/<hash>.xml ; templates -> assets/json/<hash>.json
    """
    root = os.path.join(out_dir, "assets")
    index: dict = {"census": census or {}, "blocks": {}, "templates": []}
    for tag, items in (blocks or {}).items():
        d = os.path.join(root, tag)
        os.makedirs(d, exist_ok=True)
        index["blocks"][tag] = []
        for b in items:
            name = _h(b) + ".xml"
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(b)
            index["blocks"][tag].append(f"{tag}/{name}")
    if templates:
        d = os.path.join(root, "json")
        os.makedirs(d, exist_ok=True)
        for t in templates:
            name = _h(t) + ".json"
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                json.dump({"source": t}, f, ensure_ascii=False)
            index["templates"].append(f"json/{name}")
    os.makedirs(root, exist_ok=True)
    p = os.path.join(root, "index.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(index, f, indent=1)
    return p


def _cli_ids(src, args) -> int:
    from ..bytecode.dump import Values
    from ..bytecode.live import find_functions
    from .refs import list_assets, summary, write_list
    if not args.out:
        print("error: --ids needs --out DIR")
        return 2
    assets = list_assets(src, Values(src, find_functions(src)).script_of, args.scripts)
    os.makedirs(args.out, exist_ok=True)
    write_list(os.path.join(args.out, "assets.jsonl"), assets)
    r = summary(assets)
    print(json.dumps(r) if args.json else ", ".join(f"{k} {v}" for k, v in r.items()))
    return 0 if assets else 1


def cli_assets(args) -> int:
    """args: pid,name,source,out,json + optional tag (list; repeatable), json_key, census (bool),
    max_block."""
    from ..proc.source import open_source
    if not any(getattr(args, k, None) for k in ("ids", "census", "tag", "json_key")):
        print("error: nothing to do; give --census, --tag, --json-key or --ids")
        return 2
    try:
        src = open_source(getattr(args, "pid", None), getattr(args, "name", None),
                          getattr(args, "source", None))
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}")
        return 2
    if getattr(args, "ids", False):
        return _cli_ids(src, args)
    mb = getattr(args, "max_block", None) or 16384
    tags = getattr(args, "tag", None) or []
    if isinstance(tags, str):
        tags = [tags]
    census = tag_census(src, max_block=max(mb, 32768)) if getattr(args, "census", False) else None
    blocks = {t: harvest_blocks(src, t, max_block=mb) for t in tags}
    key = getattr(args, "json_key", None)
    templates = harvest_json_templates(src, key) if key else None
    summary = {"census": census, "blocks": {t: len(v) for t, v in blocks.items()},
               "templates": len(templates) if templates is not None else None}
    if getattr(args, "out", None):
        write_assets(args.out, blocks, templates, census)
    if getattr(args, "json", False):
        print(json.dumps(summary))
    else:
        for t, c in sorted((census or {}).items(), key=lambda x: -x[1])[:40]:
            print(f"{c:6d}  <{t}>")
        for t, v in blocks.items():
            print(f"{len(v):6d}  {t} blocks")
        if templates is not None:
            print(f"{len(templates):6d}  json templates")
    return 0
