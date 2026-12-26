"""Environment probe: find the Roblox process, test read-only access, in-game hint, drivers.

Everything here is read-only: OpenProcess is only tried with query/read rights.
"""
from __future__ import annotations

import csv
import io
import subprocess
import sys

DEFAULT_NAME = "RobloxPlayerBeta.exe"
# (label, access mask) -- read/query rights only
ACCESS_TESTS = [
    ("PROCESS_QUERY_LIMITED_INFORMATION", 0x1000),
    ("PROCESS_QUERY_INFORMATION", 0x0400),
    ("PROCESS_VM_READ", 0x0010),
    ("QUERY_INFORMATION|VM_READ", 0x0410),
]
AC_KEYWORDS = ("byfron", "hyperion", "tempest", "roblox", "anticheat", "anti-cheat",
               "eac", "battleye", "vanguard", "ring0", "rbx")


def _run(cmd: list[str]) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=60)
        return (r.stdout or b"").decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def find_pids(name: str = DEFAULT_NAME) -> list[int]:
    """PIDs of processes whose image name equals `name` (case-insensitive)."""
    try:
        import psutil
        return sorted(p.pid for p in psutil.process_iter(["name"])
                      if (p.info.get("name") or "").lower() == name.lower())
    except ImportError:
        pass
    if sys.platform != "win32":
        return []
    out = _run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"])
    pids = []
    for row in csv.reader(io.StringIO(out)):
        if len(row) >= 2 and row[0].lower() == name.lower():
            pids.append(int(row[1]))
    return sorted(pids)


def access_report(pid: int) -> dict[str, bool]:
    """Which read-only access masks OpenProcess grants. Empty dict off Windows."""
    if sys.platform != "win32":
        return {}
    from . import mem
    res = {}
    for label, mask in ACCESS_TESTS:
        mem._init_win()
        h = mem._k32.OpenProcess(mask, False, pid)
        res[label] = bool(h)
        if h:
            mem._k32.CloseHandle(h)
    return res


def working_set_mb(pid: int) -> float | None:
    try:
        import psutil
        return round(psutil.Process(pid).memory_info().rss / 1048576, 1)
    except Exception:
        pass
    if sys.platform != "win32":
        return None
    out = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
    for row in csv.reader(io.StringIO(out)):
        if len(row) >= 5:
            digits = "".join(c for c in row[4] if c.isdigit())
            if digits:
                return round(int(digits) / 1024, 1)
    return None


def pid_exists(pid: int) -> bool:
    """False only when the system says there is no such process."""
    try:
        import psutil
        return psutil.pid_exists(pid)
    except ImportError:
        pass
    if sys.platform != "win32":
        return True
    out = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
    return not out or any(len(row) >= 2 and row[1] == str(pid) for row in csv.reader(io.StringIO(out)))


def udp_sockets(pid: int) -> tuple[int, int | None] | None:
    """(udp endpoints owned by pid, of which have a remote peer); None if undeterminable.
    Windows does not tell the peer of a UDP endpoint, so the second count is None there."""
    try:
        import psutil
        conns = [c for c in psutil.net_connections(kind="udp") if c.pid == pid]
        return len(conns), None if sys.platform == "win32" else sum(1 for c in conns if c.raddr)
    except Exception:
        pass
    if sys.platform != "win32":
        return None
    out = _run(["netstat", "-ano", "-p", "UDP"])
    lines = [ln.split() for ln in out.splitlines() if ln.strip().endswith(str(pid))]
    lines = [p for p in lines if p and p[0].upper() == "UDP" and p[-1] == str(pid)]
    return len(lines), None


def driver_info() -> dict | None:
    """Loaded driver count and anti-cheat-looking names (driverquery). None off Windows."""
    if sys.platform != "win32":
        return None
    out = _run(["driverquery", "/FO", "CSV", "/NH"])
    rows = [ln for ln in out.splitlines() if ln.strip()]
    return {"count": len(rows),
            "anticheat_matches": [ln.strip() for ln in rows if any(k in ln.lower() for k in AC_KEYWORDS)]}


def probe(name: str = DEFAULT_NAME, pid: int | None = None) -> dict:
    """Full probe. result['found'] is False when no matching process exists."""
    pids = [pid] if pid is not None else find_pids(name)
    found = [p for p in pids if pid is None or pid_exists(p)]
    res: dict = {"name": name, "pids": pids, "found": bool(found), "processes": [],
                 "drivers": driver_info(), "platform": sys.platform}
    for p in found:
        udp = udp_sockets(p)
        res["processes"].append({
            "pid": p,
            "access": access_report(p),
            "working_set_mb": working_set_mb(p),
            "udp_sockets": udp[0] if udp else None,
            "udp_with_peer": udp[1] if udp else None,
            "in_game_hint": udp[1] > 0 if udp and udp[1] is not None else None,
        })
    return res


def format_report(r: dict) -> str:
    if not r["found"]:
        return f"No process found for {r['name']}" + (f" (pid {r['pids']})" if r["pids"] else "") + "."
    lines = [f"{r['name']}: {len(r['processes'])} process(es)"]
    for p in r["processes"]:
        peer, hint = ("unknown" if v is None else v for v in (p["udp_with_peer"], p["in_game_hint"]))
        acc = ", ".join(f"{k}={'ok' if v else 'DENIED'}" for k, v in p["access"].items()) or "n/a"
        lines += [f"  pid {p['pid']}", f"    access: {acc}",
                  f"    working set: {p['working_set_mb']} MB",
                  f"    udp sockets: {p['udp_sockets']} (with peer {peer}), in-game hint: {hint}"]
    d = r["drivers"]
    if d is not None:
        lines.append(f"  loaded drivers: {d['count']}; anti-cheat-like matches: {len(d['anticheat_matches'])}")
    return "\n".join(lines)
