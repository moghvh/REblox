"""`properties`: PROJECT/properties/layout.json for the classes of a captured place. Studio is measured once per
(Studio version, client version); the result is kept for the user and proven again on every capture."""
from __future__ import annotations

import json
import os
import tempfile
import time

from ..engine.ruler import UPLOADS
from ..project.model import Place, _load, _store
from .measure import NOT_MADE
from .proof import ENOUGH, placed, prove

CACHE = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.cache"), "reblox", "layouts")
SCHEMA = 1


def cache_file(studio: str, client: str) -> str:
    return os.path.join(CACHE, f"studio-{studio}__client-{client}.json")


def cached() -> list[dict]:
    """Every kept measurement, newest first."""
    try:
        files = [os.path.join(CACHE, f) for f in os.listdir(CACHE) if f.endswith(".json")]
    except FileNotFoundError:
        return []
    docs = [_load(f, {}) for f in sorted(files, key=os.path.getmtime, reverse=True)]
    return [d for d in docs if d.get("schema") == SCHEMA]


def client_version(place: Place) -> str:
    from ..places import stamp
    return (stamp.read_beside(place.capture) or {}).get("client_version") or "unknown"


def target(place: Place) -> str:
    """The main place's file is the project's; another place's stays with that place, so that neither replaces the
    other's proof."""
    main = place.project.data["main"] == place.id
    return os.path.join(place.project.dir if main else place.dir, "properties", "layout.json")


def inputs(place: Place, say=print) -> tuple[dict, dict]:
    """(class table, objects) of the captured place, from the files other stages wrote or made here."""
    from ..engine.reflect import Meta, reflect, tree_descriptors
    from ..proc.source import DumpFile
    from ..worldmap.instances import Index
    own = place.path("properties")      # not the project's folder: other stages look for layouts there
    src = None
    paths = []
    record = place.evidence().get("objects")
    stale = bool(record and record["stale"])       # the engine stage's files then hold another capture's addresses
    for name in ("reflect.json", "index.json"):
        theirs = place.path("engine", name)
        mine = os.path.join(own, f"{place.capture_id()}.{name}")
        path = theirs if os.path.isfile(theirs) and not stale else mine
        paths.append(path)
        if os.path.isfile(path):
            continue
        lay = _load(place.layout, None)
        if not lay or not lay.get("ok"):
            raise RuntimeError(f"no {name} and no calibrated {place.layout}; run the `engine calibrate` stage first")
        src = src or DumpFile(place.capture)
        say(f"  making {name} from the capture")
        os.makedirs(own, exist_ok=True)
        if name == "reflect.json":
            doc = reflect(Meta(src, lay["offsets"]["class_name_in_desc"]), tree_descriptors(src, lay) or [])
            if not doc["ok"]:
                raise RuntimeError(f"the client's class table could not be read: {doc.get('reason')}")
            _store(path, doc)
        else:
            Index.scan(src, lay["offsets"]).save(path)
    with open(paths[0], encoding="utf-8") as f:
        classes = json.load(f)["classes"]
    return classes, Index.load(paths[1]).obj


def studio_measure(classes: dict, wanted: list[str], say=print) -> dict:
    """One Studio session of our own for the wanted classes."""
    from ..proc.source import open_source
    from .measure import measure, seed_place
    from .studio import Studio
    tag = f"{int(time.time()) % 10**6:06d}"
    with tempfile.TemporaryDirectory(prefix="rea_layout_", ignore_cleanup_errors=True) as tmp:
        place = os.path.join(tmp, f"rea_measure_{tag}.rbxlx")
        seed_place(place, tag, wanted)
        say(f"  opening Studio to measure {len(wanted)} classes")
        with Studio(place) as studio:
            src = open_source(pid=studio.pid)
            try:
                got = measure(studio, src, classes, wanted, tag, say)
            finally:
                src.close()
            failed, version = studio.run("return version()")
            got["studio_reports"] = "" if failed else version.strip().strip('"')
    return got


def merge(old: dict, new: dict, tried: list[str]) -> dict:
    for part in ("classes", "unread", "check"):
        old[part] = {**{c: v for c, v in old.get(part, {}).items() if c not in tried}, **new[part]}
    old["terrain"] = new.get("terrain") or old.get("terrain")
    old["tried"] = sorted(set(old.get("tried", [])) | set(tried))
    old["studio_reports"] = new.get("studio_reports") or old.get("studio_reports")
    return old


def build(place: Place, *, studio: bool = True, remeasure: bool = False, say=print) -> dict:
    """Write the property layout of a place (see `target`) and return it."""
    from ..proc.source import DumpFile
    from .studio import file_version, studio_exe
    client = client_version(place)
    classes, objects = inputs(place, say)
    by = placed(objects)
    wanted = sorted(set(by) & set(classes) | {c for c in ("Part", "Attachment", "Frame", "SoundGroup", "Camera",
                                                          "Terrain", "Lighting", "ObjectValue") if c in classes})
    try:
        version = file_version(studio_exe())
    except RuntimeError:
        version = None
    have = cached()
    exact = next((d for d in have if d["client"] == client and d["studio"] == version), None)
    if exact and not remeasure:
        kept, how = exact, "measured for this Studio and client version"
    else:
        # another build's layout: only if it proves itself on this capture, and only when Studio is not used
        other = None if studio else next(iter(have), None)
        if other:
            kept, how = other, f"reused from Studio {other['studio']}, client {other['client']}"
        elif version and studio:
            # what an earlier run measured stays for the classes that are not measured again
            kept, how = exact or {"schema": SCHEMA, "studio": version, "client": client}, "measured for this capture"
        else:
            raise RuntimeError("no kept layout and no Studio to measure with")
    missing = [c for c in wanted if c not in UPLOADS and (remeasure or c not in kept.get("tried", []))]
    if missing and studio and kept["studio"] == version:
        got = studio_measure(classes, missing, say)
        silent = set(got.get("unanswered", ()))     # not tried as far as later runs are concerned
        kept = merge(kept, got, [c for c in missing if c not in silent])
        _store(cache_file(kept["studio"], kept["client"]), kept)
    say(f"  proving the layout on {sum(map(len, by.values()))} captured objects")
    src = DumpFile(place.capture)
    try:
        doc = prove(src, kept, objects)
    finally:
        src.close()
    if doc["shift_check"]["failed"]:
        raise RuntimeError(f"the layout does not fit this capture ({doc['shift_check']['failed']})"
                           + ("; measure with Studio" if how.startswith("reused") else "; --remeasure measures again"))
    for c in by:
        if c not in doc["classes"] and c not in doc["unread"]:
            doc["unread"][c] = {"*": NOT_MADE if c in UPLOADS else
                                "not measured" if c not in kept.get("tried", []) else "nothing placed"}
    # a kept measurement also holds classes of other captures: they are not this one's
    doc["unread"] = {c: v for c, v in doc["unread"].items() if c in by}
    doc = {"kind": "property_layout", "schema": SCHEMA, "place": place.id, "capture": place.capture_id(),
           "studio": kept["studio"], "studio_reports": kept.get("studio_reports"), "client": client, "from": how,
           "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **doc}
    _store(target(place), doc)
    return doc


def summary(doc: dict) -> dict:
    """Counts over the classes of the capture."""
    here = {c: p for c, p in doc["proof"].items() if p["objects"]}
    return {"classes_in_capture": len({*here, *(c for c in doc["unread"])}),
            "classes_with_layout": sum(bool(p["properties"]) for p in here.values()),
            "proven": sum(p["status"] == "proven" for p in here.values()),
            "unproven": sum(p["status"] == "unproven" and bool(p["properties"]) for p in here.values()),
            "objects_covered": sum(p["objects"] for p in here.values()),
            "properties": sum(p["properties"] for p in here.values()),
            "unread_properties": sum(len(v) for c, v in doc["unread"].items() if c in here),
            "held_right": sum(p["held_right"] for p in here.values()),
            "held_wrong": sum(p["held_wrong"] for p in here.values()),
            "values_checked": sum(p["values"] for p in here.values()),
            "values_sane": sum(p["sane"] for p in here.values()),
            "shift": doc["shift"], "enough_objects": ENOUGH}
